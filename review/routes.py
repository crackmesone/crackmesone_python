"""
Reviewer Tool Routes - Flask Blueprint for managing crackme submissions.

This module provides a web interface for reviewers and admins to:
- Approve/reject pending crackme and solution submissions
- Manage approved content (admin only)
- Manage user accounts (admin only)
- Manage reviewer accounts (admin only)
"""

from flask import (
    Blueprint, render_template, request, redirect,
    url_for, abort, send_file, session, jsonify
)
from html import escape as html_escape
import datetime
from datetime import timezone
import json
import os
import random
import re
import shutil
import string
import tempfile
import threading

import bcrypt
import requests
from rustyzipper import compress_file, EncryptionMethod
from bson.objectid import ObjectId
from werkzeug.utils import secure_filename

from review.logger import log_reviewer_operation
from review.auth import (
    REVIEWER_ADMIN_KEY,
    REVIEWER_CSRF_KEY,
    REVIEWER_SESSION_KEY,
    admin_required,
    clear_reviewer_session,
    configure as configure_reviewer_auth,
    generate_csrf_token,
    get_current_reviewer,
    hash_string,
    token_required,
    validate_csrf_token,
)
from app.services.crypto import get_obfuscation_salt
from app.services.view import is_valid_hexid
from app.services.labels import get_label_groups, normalize_labels
from app.services.crackme_fields import (
    ARCH_CHOICES, LANG_CHOICES, PLATFORM_CHOICES,
)
from app.services.flag import (
    FLAG_FORMAT_HINT, is_valid_flag_format, normalize_flag
)
from app.services.archive import (
    is_archive_password_protected, is_unsupported_archive
)
from app.models.label_request import (
    label_requests_pending, count_pending_label_requests, label_request_by_hexid,
    label_request_set_status, STATUS_APPROVED, STATUS_REJECTED,
)
from app.models.account_deletion_request import (
    account_deletion_requests_pending, count_pending_account_deletion_requests,
    account_deletion_request_by_hexid, account_deletion_request_set_status,
)
from app.services.email import send_email
from app.models.errors import ErrNoResult


# =============================================================================
# Configuration and Constants
# =============================================================================

# Deduce CRACKMESONE_DIR from script location (parent of review/ folder)
CRACKMESONE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# Blueprint setup
reviewer_bp = Blueprint('reviewer', __name__,
                        template_folder='templates',
                        url_prefix='/review')

# Module-level configuration (set by init_reviewer)
PASSWORD_SALT = None
DISCORD_WEBHOOK_PUBLIC = None
SITE_BASE_URL = 'https://crackmes.one'
WRITEUP_OBFUSCATION_SALT = None
g_crackmesone_db = None
users = {}
USERS_FILE = os.path.join(os.path.dirname(__file__), 'users.json')

# Archive password for approved submissions
ARCHIVE_PASSWORD = 'crackmes.one'


# =============================================================================
# Initialization
# =============================================================================

def init_reviewer(app):
    """
    Initialize reviewer module with app configuration.

    Reads configuration from the Flask app config and loads reviewer
    credentials from users.json.

    Args:
        app: Flask application instance with config containing:
            - REVIEWER_PASSWORD_SALT: Salt for hashing reviewer passwords
            - DISCORD_CONFIG: Dict with Enabled and WebhookPublic keys
    """
    global PASSWORD_SALT, DISCORD_WEBHOOK_PUBLIC, SITE_BASE_URL, WRITEUP_OBFUSCATION_SALT, g_crackmesone_db, users

    PASSWORD_SALT = app.config.get(
        'REVIEWER_PASSWORD_SALT',
        os.getenv('REVIEWER_PASSWORD_SALT')
    )

    discord_config = app.config.get('DISCORD_CONFIG', {})
    if discord_config.get('Enabled', False):
        DISCORD_WEBHOOK_PUBLIC = discord_config.get('WebhookPublic', '')

    site_config = app.config.get('APP_CONFIG', {}).get('Site', {})
    SITE_BASE_URL = site_config.get('BaseURL', 'https://crackmes.one')

    WRITEUP_OBFUSCATION_SALT = get_obfuscation_salt(app.config)

    from app.services.database import get_db
    g_crackmesone_db = get_db()

    if os.path.exists(USERS_FILE):
        with open(USERS_FILE, 'r') as f:
            users.update(json.load(f))

    configure_reviewer_auth(users)


def save_users():
    """
    Persist reviewer users to users.json file.

    Writes the current state of the users dict to disk with indentation
    for readability.
    """
    with open(USERS_FILE, 'w') as f:
        json.dump(users, f, indent=2)


@reviewer_bp.context_processor
def inject_csrf_token():
    """Make csrf_token function available in all templates."""
    return {'csrf_token': generate_csrf_token}


# =============================================================================
# File and Path Helpers
# =============================================================================

def get_tmp_dir(item_type):
    """
    Get the temporary directory path for pending submissions.

    Args:
        item_type: Either 'crackme' or 'solution'

    Returns:
        Absolute path to the tmp directory for that item type
    """
    return os.path.join(CRACKMESONE_DIR, 'tmp', item_type)


def get_static_dir(item_type):
    """
    Get the static directory path for approved submissions.

    Args:
        item_type: Either 'crackme' or 'solution'

    Returns:
        Absolute path to the static directory for that item type
    """
    return os.path.join(CRACKMESONE_DIR, 'static', item_type)


def get_source_dir():
    """
    Get the directory holding private source archives.

    Auto-validated crackmes ship with a source archive that only reviewers may
    read, so it lives outside static/ and is never linked from the public site.

    Returns:
        Absolute path to the private source archive directory
    """
    return os.path.join(CRACKMESONE_DIR, 'private', 'crackme_source')


def delete_source_archive(hexid):
    """Remove a crackme's private source archive, if it has one."""
    try:
        os.remove(os.path.join(get_source_dir(), hexid))
    except OSError:
        pass


def find_pending_file(item_type, hexid):
    """
    Find a pending submission file by its hexid.

    Args:
        item_type: Either 'crackme' or 'solution'
        hexid: The hexid to search for

    Returns:
        The hexid (lowercase) if file exists, empty string if not found
    """
    if not is_valid_hexid(hexid):
        return ""

    hexid = hexid.lower()
    file_path = os.path.join(get_tmp_dir(item_type), hexid)
    return hexid if os.path.exists(file_path) else ""


def count_pending_items(item_type):
    """
    Count pending submissions of a given type.

    Args:
        item_type: Either 'crackme' or 'solution'

    Returns:
        Number of valid pending submission files
    """
    tmp_dir = get_tmp_dir(item_type)
    if not os.path.exists(tmp_dir):
        return 0
    return sum(
        1 for f in os.listdir(tmp_dir)
        if is_valid_hexid(f)
    )


# =============================================================================
# Database Helpers
# =============================================================================

def find_user_by_email_or_name(query):
    """
    Find a user by email or username (case-insensitive).

    Args:
        query: Email address or username to search for

    Returns:
        User document if found, None otherwise
    """
    escaped = re.escape(query)
    user_collection = g_crackmesone_db.user

    # Try email first
    user = user_collection.find_one({
        "email": {"$regex": f"^{escaped}$", "$options": "i"}
    })
    if user:
        return user

    # Try username
    return user_collection.find_one({
        "name": {"$regex": f"^{escaped}$", "$options": "i"}
    })


# =============================================================================
# Notification Helpers
# =============================================================================

def send_user_notification(username, text):
    """
    Send an in-app notification to a user.

    Creates a notification document in the database and increments
    the user's unread notification count.

    Args:
        username: Target user's username
        text: Notification message text
    """
    notif_coll = g_crackmesone_db.notifications
    users_coll = g_crackmesone_db.user

    ins_id = notif_coll.insert_one({
        "user": username,
        "time": datetime.datetime.now(timezone.utc),
        "seen": False,
        "text": text
    }).inserted_id

    notif_coll.find_one_and_update(
        {'_id': ins_id},
        {'$set': {'hexid': str(ins_id)}}
    )
    users_coll.update_one(
        {'name': username},
        {'$inc': {'unread_notifications': 1}}
    )


def post_discord_notification(title, description, fields):
    """
    Send a Discord webhook notification for approved content.

    Args:
        title: Embed title (e.g., "New crackme approved")
        description: Embed description
        fields: List of field dicts with 'name', 'value', 'inline' keys
    """
    if not DISCORD_WEBHOOK_PUBLIC:
        return

    timestamp = (
        datetime.datetime.utcnow()
        .replace(tzinfo=timezone.utc)
        .isoformat(timespec='milliseconds')
        .replace('+00:00', 'Z')
    )

    data = {
        "embeds": [{
            "title": title,
            "description": description,
            "color": 65280,  # Green
            "author": {
                "name": "crackmes.one",
                "url": SITE_BASE_URL,
                "icon_url": "https://i.imgur.com/YORPaBo.png"
            },
            "fields": fields,
            "footer": {
                "text": "crackmes.one",
                "icon_url": "https://i.imgur.com/YORPaBo.png"
            },
            "timestamp": timestamp,
        }]
    }

    try:
        requests.post(DISCORD_WEBHOOK_PUBLIC, json=data, timeout=10)
    except Exception as e:
        print(f"Discord notification error: {e}")


def notify_crackme_approved(crackme_name, crackme_uuid, author):
    """
    Send Discord notification for an approved crackme.

    Args:
        crackme_name: Name of the crackme
        crackme_uuid: Hex ID of the crackme
        author: Author's username
    """
    post_discord_notification(
        "New crackme approved",
        "New crackme has been approved on crackmes.one",
        [
            {
                "name": "Challenge",
                "value": f"[{crackme_name}]({SITE_BASE_URL}/crackme/{crackme_uuid})",
                "inline": True
            },
            {
                "name": "Crackme author",
                "value": f"[{author}]({SITE_BASE_URL}/user/{author})",
                "inline": True
            },
            {
                "name": "Download crackme",
                "value": f"[Link]({SITE_BASE_URL}/static/crackme/{crackme_uuid}.zip)",
                "inline": True
            }
        ]
    )


def notify_solution_approved(crackme_name, crackme_uuid, solution_uuid, author):
    """
    Send Discord notification for an approved solution.

    Args:
        crackme_name: Name of the related crackme
        crackme_uuid: Hex ID of the related crackme
        solution_uuid: Hex ID of the solution
        author: Solution author's username
    """
    post_discord_notification(
        "New solution approved",
        "New solution has been approved on crackmes.one",
        [
            {
                "name": "Challenge",
                "value": f"[{crackme_name}]({SITE_BASE_URL}/crackme/{crackme_uuid})",
                "inline": True
            },
            {
                "name": "Solution author",
                "value": f"[{author}]({SITE_BASE_URL}/user/{author})",
                "inline": True
            },
            {
                "name": "View solution",
                "value": f"[Link]({SITE_BASE_URL}/solution/{solution_uuid})",
                "inline": True
            }
        ]
    )


# =============================================================================
# Archive Helpers
# =============================================================================

def _safe_archive_filename(filename, fallback="unnamed"):
    """Return a filesystem-safe archive member name.

    Uses werkzeug.secure_filename and falls back when the result is empty
    (for example after sanitizing '.', '..', or names with only unsafe
    characters).
    """
    return secure_filename(filename or "") or fallback


def create_password_protected_zip(source_path, dest_path_without_ext, filename_in_archive):
    """
    Create a password-protected zip archive.

    Stages the source file in a unique temporary directory under the desired
    archive name, creates the zip, then always removes the staging directory.

    Args:
        source_path: Path to the file to archive
        dest_path_without_ext: Destination path without .zip extension
        filename_in_archive: Name the file should have inside the archive

    Returns:
        Tuple of (success: bool, error_message: str or None)
    """
    dest_path = dest_path_without_ext + '.zip'
    archive_name = _safe_archive_filename(filename_in_archive)
    staging_root = os.path.join(CRACKMESONE_DIR, 'tmp')
    staging_dir = None
    temp_path = None

    try:
        os.makedirs(staging_root, exist_ok=True)
        staging_dir = tempfile.mkdtemp(prefix='zipstage_', dir=staging_root)
        temp_path = os.path.join(staging_dir, archive_name)
        shutil.move(source_path, temp_path)
        compress_file(temp_path, dest_path, password=ARCHIVE_PASSWORD, encryption=EncryptionMethod.ZIPCRYPTO, suppress_warning=True)
        return True, None

    except Exception as e:
        if temp_path and os.path.exists(temp_path):
            try:
                shutil.move(temp_path, source_path)
            except Exception:
                pass
        if os.path.exists(dest_path):
            try:
                os.remove(dest_path)
            except Exception:
                pass
        return False, f"Error creating zip: {str(e)}"
    finally:
        if staging_dir:
            shutil.rmtree(staging_dir, ignore_errors=True)


# =============================================================================
# Pending Submission Operations
# =============================================================================

def find_pending_solution(hexid):
    """
    Find a pending (not-yet-visible) solution by its hexid.

    Unlike find_pending_file, this is driven by the database rather than the
    presence of a tmp file, because markdown-only writeups have no tmp file.

    Returns:
        The lowercase hexid if a pending solution exists, empty string otherwise.
    """
    if not is_valid_hexid(hexid):
        return ""

    hexid = hexid.lower()
    doc = g_crackmesone_db.solution.find_one(
        {'hexid': hexid, 'visible': False, 'deleted': {'$ne': True}},
        {'_id': 1}
    )
    return hexid if doc else ""


def count_pending_solutions():
    """Count pending solution submissions (DB-driven)."""
    return g_crackmesone_db.solution.count_documents(
        {'visible': False, 'deleted': {'$ne': True}}
    )


def get_pending_solutions():
    """
    Get list of pending solution submissions for review.

    Driven by the database (solutions with visible=False) so that markdown-only
    writeups, which have no tmp file, still appear in the queue.

    Returns:
        Tuple of (solutions_list, error_string or None)
        Each solution dict contains: crackme_name, solution_author,
        solution_uuid, crackme_uuid, date
    """
    solutions = []
    errors = []

    cursor = g_crackmesone_db.solution.find(
        {'visible': False, 'deleted': {'$ne': True}}
    )
    for solution_obj in cursor:
        crackme_obj = g_crackmesone_db.crackme.find_one({
            "_id": solution_obj["crackmeid"]
        })

        if not crackme_obj:
            errors.append(
                f"Crackme for solution {solution_obj['hexid']} not found in DB"
            )
            continue

        solutions.append({
            "crackme_name": crackme_obj["name"],
            "solution_author": solution_obj["author"],
            "solution_uuid": solution_obj["hexid"],
            "crackme_uuid": crackme_obj["hexid"],
            "date": solution_obj["created_at"]
        })

    return solutions, "\n".join(errors) if errors else None


def get_pending_crackmes():
    """
    Get list of pending crackme submissions for review.

    Reads files from tmp/crackme and looks up metadata from database.

    Returns:
        Tuple of (crackmes_list, error_string or None)
        Each crackme dict contains: name, date, crackme_author, crackme_uuid
    """
    tmp_dir = get_tmp_dir('crackme')
    if not os.path.exists(tmp_dir):
        return [], "Crackme directory not found"

    crackmes = []
    errors = []

    for filename in os.listdir(tmp_dir):
        if not is_valid_hexid(filename):
            continue

        # is_valid_hexid guarantees valid ObjectId format (24 hex chars)
        crackme_uuid = filename
        crackme_obj = g_crackmesone_db.crackme.find_one({
            "_id": ObjectId(crackme_uuid)
        })

        if not crackme_obj:
            errors.append(f"File {filename}'s uuid not found in db")
            continue

        crackmes.append({
            "name": crackme_obj["name"],
            "date": crackme_obj["created_at"],
            "crackme_author": crackme_obj["author"],
            "crackme_uuid": crackme_obj["hexid"]
        })

    return crackmes, "\n".join(errors) if errors else None


def get_solution_details(uuid):
    """
    Get detailed information about a solution by UUID.

    Args:
        uuid: Solution's hex ID

    Returns:
        Tuple of (solution_dict, error_string)
        Solution dict contains: info, solution_uuid, solution_author,
        crackme_name, crackme_uuid
    """
    if not ObjectId.is_valid(uuid):
        return None, "Invalid uuid"

    solution_obj = g_crackmesone_db.solution.find_one({
        "_id": ObjectId(uuid)
    })

    if not solution_obj:
        return None, "Solution not found in database"

    crackme_obj = g_crackmesone_db.crackme.find_one({
        "_id": solution_obj["crackmeid"]
    })

    return {
        "info": solution_obj["info"],
        "solution_uuid": uuid,
        "solution_author": solution_obj["author"],
        "crackme_name": crackme_obj["name"] if crackme_obj else "Unknown",
        "crackme_uuid": str(solution_obj["crackmeid"]),
        "content": solution_obj.get("content"),
        "has_attachment": bool(solution_obj.get("has_attachment"))
    }, None


def get_crackme_details(uuid):
    """
    Get detailed information about a crackme by UUID.

    Args:
        uuid: Crackme's hex ID

    Returns:
        Tuple of (crackme_dict, error_string)
        Crackme dict contains: info, crackme_uuid, name, author,
        lang, arch, platform
    """
    if not ObjectId.is_valid(uuid):
        return None, "Invalid uuid"

    crackme_obj = g_crackmesone_db.crackme.find_one({
        "_id": ObjectId(uuid)
    })

    if not crackme_obj:
        return None, "Crackme not found in database"

    return {
        "info": crackme_obj["info"],
        "crackme_uuid": uuid,
        "name": crackme_obj["name"],
        "author": crackme_obj["author"],
        "lang": crackme_obj["lang"],
        "arch": crackme_obj["arch"],
        "platform": crackme_obj["platform"],
        "labels": crackme_obj.get("labels", []),
        # Auto-validation. The flag is reviewer-only data: it reaches this
        # template and nowhere else.
        "flag": crackme_obj.get("flag"),
        "auto_validation": bool(crackme_obj.get("flag")),
        "has_source_archive": bool(crackme_obj.get("source_original_filename")),
        "difficulty": crackme_obj.get("difficulty", 0),
        "official_difficulty": crackme_obj.get("official_difficulty")
    }, None


def reject_pending_crackme(hexid, reject_reason=None):
    """
    Reject a pending crackme submission.

    Deletes the crackme from database, removes associated ratings,
    deletes the file from tmp/, and notifies the author.

    Args:
        hexid: The hexid of the pending crackme
        reject_reason: Optional reason to include in notification

    Returns:
        Tuple of (success: bool, message: str)
    """
    if not is_valid_hexid(hexid):
        return False, "Invalid hexid format"

    try:
        crackme = g_crackmesone_db.crackme.find_one({'hexid': hexid})
        if not crackme:
            return False, "Crackme not found in database"

        # Delete from database
        g_crackmesone_db.crackme.delete_one({'hexid': hexid})
        g_crackmesone_db.rating_difficulty.delete_many({"crackmehexid": hexid})
        g_crackmesone_db.rating_quality.delete_many({"crackmehexid": hexid})

        # Remove file
        file_path = os.path.join(get_tmp_dir('crackme'), hexid)
        if os.path.exists(file_path):
            os.remove(file_path)

        # A rejected submission's private source archive has no reason to stay
        # on disk.
        delete_source_archive(hexid)

        # Notify author
        notif_text = f"Your crackme '{html_escape(crackme['name'])}' has been rejected!"
        if reject_reason:
            notif_text += f" Reason: {html_escape(reject_reason)}"
        send_user_notification(crackme["author"], notif_text)

        return True, f"Crackme '{crackme['name']}' rejected successfully"

    except Exception as e:
        return False, f"Error rejecting crackme: {str(e)}"


def reject_pending_solution(hexid, reject_reason=None):
    """
    Reject a pending solution submission.

    Deletes the solution from database, removes the file from tmp/,
    and notifies the author.

    Args:
        hexid: The hexid of the pending solution
        reject_reason: Optional reason to include in notification

    Returns:
        Tuple of (success: bool, message: str)
    """
    if not is_valid_hexid(hexid):
        return False, "Invalid hexid format"

    try:
        solution = g_crackmesone_db.solution.find_one({'hexid': hexid})
        if not solution:
            return False, "Solution not found in database"

        # Get crackme name for notification
        crackme = g_crackmesone_db.crackme.find_one({
            '_id': solution["crackmeid"]
        })
        crackme_name = crackme["name"] if crackme else "Unknown"

        # Delete from database
        g_crackmesone_db.solution.delete_one({'hexid': hexid})

        # Remove file
        file_path = os.path.join(get_tmp_dir('solution'), hexid)
        if os.path.exists(file_path):
            os.remove(file_path)

        # Notify author
        notif_text = f"Your solution for '{html_escape(crackme_name)}' has been rejected!"
        if reject_reason:
            notif_text += f" Reason: {html_escape(reject_reason)}"
        send_user_notification(solution["author"], notif_text)

        return True, f"Solution for '{crackme_name}' rejected successfully"

    except Exception as e:
        return False, f"Error rejecting solution: {str(e)}"


def approve_pending_crackme(hexid):
    """
    Approve a pending crackme submission.

    Sets the crackme as visible, creates a password-protected zip in
    static/crackme/, and notifies the author.

    Args:
        hexid: The hexid of the pending crackme

    Returns:
        Tuple of (success: bool, message: str)
    """
    if not is_valid_hexid(hexid):
        return False, "Invalid hexid format"

    try:
        crackme = g_crackmesone_db.crackme.find_one({'hexid': hexid})
        if not crackme:
            return False, "Crackme not found in database"

        # Get original filename from database
        original_filename = crackme.get('original_filename') or hexid

        # Set visible
        g_crackmesone_db.crackme.update_one(
            {'hexid': hexid},
            {'$set': {'visible': True}}
        )

        # Create archive
        source_path = os.path.join(get_tmp_dir('crackme'), hexid)
        if not os.path.exists(source_path):
            return False, "Crackme file not found in tmp directory"

        dest_path = os.path.join(get_static_dir('crackme'), hexid)
        success, error = create_password_protected_zip(
            source_path, dest_path, original_filename
        )

        if not success:
            # Revert visibility on failure
            g_crackmesone_db.crackme.update_one(
                {'hexid': hexid},
                {'$set': {'visible': False}}
            )
            return False, error

        # Notify author
        send_user_notification(
            crackme["author"],
            f"Your crackme '<a href=\"/crackme/{crackme['hexid']}\">{html_escape(crackme['name'])}</a>' has been accepted!"
        )

        return True, f"Crackme '{crackme['name']}' approved successfully"

    except Exception as e:
        return False, f"Error approving crackme: {str(e)}"


def approve_pending_solution(hexid):
    """
    Approve a pending solution submission.

    Sets the solution as visible, creates a password-protected zip in
    static/solution/, notifies both the solution author and crackme author,
    and increments the crackme's solution count.

    Args:
        hexid: The hexid of the pending solution

    Returns:
        Tuple of (success: bool, message: str)
    """
    if not is_valid_hexid(hexid):
        return False, "Invalid hexid format"

    try:
        solution = g_crackmesone_db.solution.find_one({'hexid': hexid})
        if not solution:
            return False, "Solution not found in database"

        content = solution.get('content')
        original_filename = solution.get('original_filename') or hexid

        crackme = g_crackmesone_db.crackme.find_one({
            '_id': solution["crackmeid"]
        })
        if not crackme:
            return False, "Related crackme not found"

        crackme_name = crackme["name"]

        # The writeup body is the DB markdown content and/or an uploaded attachment.
        # Markdown is served inline; only an uploaded attachment produces a download.
        attachment_path = os.path.join(get_tmp_dir('solution'), hexid)
        has_attachment = os.path.exists(attachment_path)
        if not content and not has_attachment:
            return False, "Solution has no writeup content or attachment"

        # Set visible
        g_crackmesone_db.solution.update_one(
            {'hexid': hexid},
            {'$set': {'visible': True}}
        )

        # Only create a downloadable archive when the user attached a file.
        # A markdown-only writeup has nothing to download - it is shown inline.
        if has_attachment:
            dest_path = os.path.join(get_static_dir('solution'), hexid)
            success, error = create_password_protected_zip(
                attachment_path, dest_path, original_filename
            )

            if not success:
                g_crackmesone_db.solution.update_one(
                    {'hexid': hexid},
                    {'$set': {'visible': False}}
                )
                return False, error

        # Notify solution author
        send_user_notification(
            solution["author"],
            f"Your solution for '<a href=\"/crackme/{crackme['hexid']}\">{html_escape(crackme_name)}</a>' has been accepted!"
        )

        # Notify crackme author
        send_user_notification(
            crackme["author"],
            f"A new solution for your crackme '<a href=\"/crackme/{crackme['hexid']}\">{html_escape(crackme_name)}</a>' "
            f"has been submitted by: <a href=\"/user/{html_escape(solution['author'])}\">{html_escape(solution['author'])}</a>"
        )

        return True, f"Solution for '{crackme_name}' approved successfully"

    except Exception as e:
        return False, f"Error approving solution: {str(e)}"


# =============================================================================
# Approved Content Deletion
# =============================================================================

def delete_approved_solution(solution_uuid):
    """
    Delete an already-approved solution.

    Removes the solution from database, deletes the zip file,
    and decrements the crackme's solution count.

    Args:
        solution_uuid: Solution's hex ID

    Returns:
        Status message string
    """
    if not ObjectId.is_valid(solution_uuid):
        return "Invalid UUID format"

    solution = g_crackmesone_db.solution.find_one({
        "_id": ObjectId(solution_uuid)
    })

    if not solution:
        return "Solution not found in database"

    crackme_id = solution.get("crackmeid")
    zip_path = os.path.join(
        get_static_dir('solution'),
        f"{solution_uuid}.zip"
    )

    # Delete zip file (if exists)
    try:
        os.remove(zip_path)
    except Exception:
        pass

    # Delete from database
    g_crackmesone_db.solution.delete_one({"_id": ObjectId(solution_uuid)})

    # Decrement crackme solution count (always, as long as solution was in database)
    if crackme_id:
        try:
            g_crackmesone_db.crackme.update_one(
                {"_id": crackme_id},
                {"$inc": {"nbsolutions": -1}}
            )
        except Exception as e:
            print(f"Error decrementing solution count: {e}")

    return "Solution deleted"


def delete_approved_crackme(crackme_uuid):
    """
    Delete an already-approved crackme with cascade deletion.

    Deletes the crackme, all its solutions, comments, and ratings.

    Args:
        crackme_uuid: Crackme's hex ID

    Returns:
        Status message string with deletion counts
    """
    if not ObjectId.is_valid(crackme_uuid):
        return "Invalid crackme uuid"

    crackme = g_crackmesone_db.crackme.find_one({
        "_id": ObjectId(crackme_uuid)
    })

    if not crackme:
        return "Crackme uuid not found"

    # Cascade delete related data
    deleted = _cascade_delete_crackme_data(
        ObjectId(crackme_uuid),
        crackme_uuid
    )

    # Delete zip file
    try:
        os.remove(os.path.join(
            get_static_dir('crackme'),
            f"{crackme_uuid}.zip"
        ))
    except Exception:
        pass

    delete_source_archive(crackme_uuid)

    # Delete crackme document
    g_crackmesone_db.crackme.delete_one({"_id": ObjectId(crackme_uuid)})

    return (
        f"Cascade deleted: {deleted['solutions']} solutions, "
        f"{deleted['comments']} comments, "
        f"{deleted['difficulty_ratings']} difficulty ratings, "
        f"{deleted['quality_ratings']} quality ratings, "
        f"{deleted['solves']} solves\n"
        "Crackme deleted"
    )


def _cascade_delete_crackme_data(crackme_id, crackme_hexid):
    """
    Delete all data associated with a crackme.

    Args:
        crackme_id: ObjectId of the crackme
        crackme_hexid: Hex ID string of the crackme

    Returns:
        Dict with counts of deleted items
    """
    deleted = {
        'solutions': 0,
        'comments': 0,
        'difficulty_ratings': 0,
        'quality_ratings': 0,
        'solves': 0,
        'flag_submissions': 0
    }

    # Delete solutions
    for solution in g_crackmesone_db.solution.find({'crackmeid': crackme_id}):
        try:
            delete_approved_solution(str(solution["_id"]))
            deleted['solutions'] += 1
        except Exception as e:
            print(f"Warning: Failed to delete solution {solution['_id']}: {e}")

    # Delete comments
    result = g_crackmesone_db.comment.delete_many({
        'crackmehexid': crackme_hexid
    })
    deleted['comments'] = result.deleted_count

    # Delete ratings
    result = g_crackmesone_db.rating_difficulty.delete_many({
        'crackmehexid': crackme_hexid
    })
    deleted['difficulty_ratings'] = result.deleted_count

    result = g_crackmesone_db.rating_quality.delete_many({
        'crackmehexid': crackme_hexid
    })
    deleted['quality_ratings'] = result.deleted_count

    # Solve records, and with them the points their solvers earned: the crackme
    # they were awarded for no longer exists to back them up.
    result = g_crackmesone_db.solve.delete_many({
        'crackme_hexid': crackme_hexid
    })
    deleted['solves'] = result.deleted_count

    result = g_crackmesone_db.flag_submission.delete_many({
        'crackme_hexid': crackme_hexid
    })
    deleted['flag_submissions'] = result.deleted_count

    return deleted


# =============================================================================
# User Account Management
# =============================================================================

def reset_user_password(user_email):
    """
    Reset a main site user's password to a random string.

    Args:
        user_email: Email address of the user

    Returns:
        Message string with new password on success, error on failure
    """
    escaped = re.escape(user_email)
    user = g_crackmesone_db.user.find_one({
        "email": {"$regex": f"^{escaped}$", "$options": "i"}
    })

    if not user:
        return "Error: No user with the email found in database"

    # Generate random password
    chars = string.ascii_letters + string.digits
    plain_password = ''.join(random.choices(chars, k=16))
    hashed = bcrypt.hashpw(plain_password.encode('utf-8'), bcrypt.gensalt())

    result = g_crackmesone_db.user.update_one(
        {"email": {"$regex": f"^{escaped}$", "$options": "i"}},
        {"$set": {"password": hashed.decode('utf-8')}}
    )

    if result.modified_count != 1:
        return "Error: Password update failed"

    return (
        f"Password reset successful.\n"
        f"Name: {user.get('name')}\n"
        f"Email: {user.get('email')}\n"
        f"New password: {plain_password}"
    )


def preview_user_deletion(user_email):
    """
    Preview what would be deleted if a user account is deleted.

    Args:
        user_email: Email address of the user

    Returns:
        Tuple of (preview_dict, error_string)
    """
    user = find_user_by_email_or_name(user_email)
    if not user:
        return None, "Error: No user found with this email address."

    username = user.get("name")
    if not username:
        return None, "Error: User has no username."

    preview = {
        'username': username,
        'email': user_email,
        'notifications': 0,
        'solutions': 0,
        'solves': 0,
        'flag_submissions': 0,
        'crackmes': 0,
        'crackme_details': [],
        'user_comments': 0,
        'difficulty_ratings': 0,
        'quality_ratings': 0,
        'total_comments': 0,
        'total_solutions_on_user_crackmes': 0
    }

    try:
        db = g_crackmesone_db

        preview['notifications'] = db.notifications.count_documents({
            "user": username
        })
        preview['solutions'] = db.solution.count_documents({
            "author": username
        })
        preview['solves'] = db.solve.count_documents({
            "user_hexid": user.get("hexid") or str(user["_id"])
        })
        preview['flag_submissions'] = db.flag_submission.count_documents({
            "user_hexid": user.get("hexid") or str(user["_id"])
        })

        # Count data for each crackme
        for crackme in db.crackme.find({"author": username}):
            hexid = crackme.get("hexid")
            cid = crackme.get("_id")

            if hexid and cid:
                detail = {
                    'name': crackme.get("name", "Unnamed"),
                    'hexid': hexid,
                    'solutions': db.solution.count_documents({"crackmeid": cid}),
                    'comments': db.comment.count_documents({"crackmehexid": hexid}),
                    'solves': db.solve.count_documents({"crackme_hexid": hexid}),
                    'difficulty_ratings': db.rating_difficulty.count_documents({
                        "crackmehexid": hexid
                    }),
                    'quality_ratings': db.rating_quality.count_documents({
                        "crackmehexid": hexid
                    })
                }
                preview['crackme_details'].append(detail)
                preview['total_solutions_on_user_crackmes'] += detail['solutions']
                preview['total_comments'] += detail['comments']

        preview['crackmes'] = len(preview['crackme_details'])

        # User's comments on other crackmes
        user_hexids = [c['hexid'] for c in preview['crackme_details']]
        if user_hexids:
            preview['user_comments'] = db.comment.count_documents({
                "author": username,
                "crackmehexid": {"$nin": user_hexids}
            })
        else:
            preview['user_comments'] = db.comment.count_documents({
                "author": username
            })

        preview['total_comments'] += preview['user_comments']
        preview['difficulty_ratings'] = db.rating_difficulty.count_documents({
            "author": username
        })
        preview['quality_ratings'] = db.rating_quality.count_documents({
            "author": username
        })

        return preview, None

    except Exception as e:
        return None, f"Error previewing deletion: {str(e)}"


def delete_user_account(user_email, admin_username=None):
    """
    Delete a main site user account and all associated data.

    Deletes: notifications, solutions, crackmes (with cascade),
    comments, ratings. Recalculates affected crackme ratings.

    Args:
        user_email: Email address of the user to delete
        admin_username: Username of admin performing deletion (for logging)

    Returns:
        Status message string
    """
    escaped = re.escape(user_email)
    user = g_crackmesone_db.user.find_one({
        "email": {"$regex": f"^{escaped}$", "$options": "i"}
    })

    if not user:
        return "Error: No user found with this email address."

    username = user.get("name")
    if not username:
        return "Error: User has no username."

    db = g_crackmesone_db
    deletion_log = []
    cascade_stats = {
        'solutions_on_user_crackmes': 0,
        'comments_on_user_crackmes': 0
    }

    try:
        # 1. Delete notifications
        result = db.notifications.delete_many({"user": username})
        deletion_log.append(f"Deleted {result.deleted_count} notifications")

        # 2. Delete the user's solve records (their score goes with the account)
        result = db.solve.delete_many({
            "user_hexid": user.get("hexid") or str(user["_id"])
        })
        deletion_log.append(f"Deleted {result.deleted_count} solves by user")

        result = db.flag_submission.delete_many({
            "user_hexid": user.get("hexid") or str(user["_id"])
        })
        deletion_log.append(
            f"Deleted {result.deleted_count} flag submissions by user"
        )

        # 2b. Delete user's solutions
        solution_count = 0
        for solution in db.solution.find({"author": username}):
            delete_approved_solution(str(solution["_id"]))
            solution_count += 1
        deletion_log.append(f"Deleted {solution_count} solutions by user")

        # 3. Delete user's crackmes with cascade
        crackmes = list(db.crackme.find({"author": username}))
        user_hexids = []
        crackme_count = 0

        for crackme in crackmes:
            hexid = crackme.get("hexid")
            if hexid:
                user_hexids.append(hexid)
                cid = crackme.get("_id")
                if cid:
                    cascade_stats['solutions_on_user_crackmes'] += \
                        db.solution.count_documents({"crackmeid": cid})
                    cascade_stats['comments_on_user_crackmes'] += \
                        db.comment.count_documents({"crackmehexid": hexid})
                delete_approved_crackme(hexid)
                crackme_count += 1

        deletion_log.append(f"Deleted {crackme_count} crackmes by user")
        deletion_log.append(
            f"  -> Cascade deleted {cascade_stats['solutions_on_user_crackmes']} "
            "solutions on user's crackmes"
        )
        deletion_log.append(
            f"  -> Cascade deleted {cascade_stats['comments_on_user_crackmes']} "
            "comments on user's crackmes"
        )

        # 4. Delete user's comments on other crackmes
        comments_to_delete = list(db.comment.find({
            "author": username,
            "crackmehexid": {"$nin": user_hexids}
        })) if user_hexids else list(db.comment.find({"author": username}))

        # Track per-crackme counts for counter updates
        comment_counts = {}
        for comment in comments_to_delete:
            hexid = comment.get("crackmehexid")
            if hexid:
                comment_counts[hexid] = comment_counts.get(hexid, 0) + 1

        if user_hexids:
            result = db.comment.delete_many({
                "author": username,
                "crackmehexid": {"$nin": user_hexids}
            })
        else:
            result = db.comment.delete_many({"author": username})
        deletion_log.append(
            f"Deleted {result.deleted_count} comments by user on other crackmes"
        )

        # Update comment counters
        for hexid, count in comment_counts.items():
            try:
                db.crackme.update_one(
                    {"_id": ObjectId(hexid)},
                    {"$inc": {"nbcomments": -count}}
                )
            except Exception:
                pass

        # 5-6. Delete ratings and track affected crackmes
        difficulty_crackmes = set()
        for rating in db.rating_difficulty.find({"author": username}):
            hexid = rating.get("crackmehexid")
            if hexid and hexid not in user_hexids:
                difficulty_crackmes.add(hexid)

        diff_result = db.rating_difficulty.delete_many({"author": username})
        deletion_log.append(
            f"Deleted {diff_result.deleted_count} difficulty ratings by user"
        )

        quality_crackmes = set()
        for rating in db.rating_quality.find({"author": username}):
            hexid = rating.get("crackmehexid")
            if hexid and hexid not in user_hexids:
                quality_crackmes.add(hexid)

        qual_result = db.rating_quality.delete_many({"author": username})
        deletion_log.append(
            f"Deleted {qual_result.deleted_count} quality ratings by user"
        )

        # 7-8. Recalculate ratings for affected crackmes
        recalc_diff = _recalculate_ratings(
            db.rating_difficulty, db.crackme, difficulty_crackmes, 'difficulty'
        )
        recalc_qual = _recalculate_ratings(
            db.rating_quality, db.crackme, quality_crackmes, 'quality'
        )
        deletion_log.append(f"Recalculated difficulty for {recalc_diff} crackmes")
        deletion_log.append(f"Recalculated quality for {recalc_qual} crackmes")

        # 9. Delete user account
        result = db.user.delete_one({"_id": user["_id"]})
        if result.deleted_count != 1:
            return "Error: Failed to delete user account"
        deletion_log.append(f"Deleted user account: {username} ({user_email})")

        # 10. Log operation
        if admin_username:
            log_reviewer_operation(
                "delete_user_account",
                admin_username,
                {
                    "deleted_user": username,
                    "email": user_email,
                    "crackmes": crackme_count,
                    "solutions": solution_count,
                    "difficulty_ratings": diff_result.deleted_count,
                    "quality_ratings": qual_result.deleted_count
                },
                success=True
            )

        return "User account deletion successful!\n" + "\n".join(deletion_log)

    except Exception as e:
        return f"Error during deletion: {str(e)}"


def _recalculate_ratings(rating_collection, crackme_collection, hexids, field):
    """
    Recalculate average ratings for affected crackmes.

    Args:
        rating_collection: MongoDB collection for ratings
        crackme_collection: MongoDB collection for crackmes
        hexids: Set of crackme hex IDs to recalculate
        field: Field name to update ('difficulty' or 'quality')

    Returns:
        Number of crackmes recalculated
    """
    count = 0
    for hexid in hexids:
        if not hexid:
            continue
        ratings = list(rating_collection.find({"crackmehexid": hexid}))
        if ratings:
            avg = sum(r["rating"] for r in ratings) / len(ratings)
        else:
            avg = 0.0
        crackme_collection.update_one(
            {"hexid": hexid},
            {"$set": {field: avg}}
        )
        count += 1
    return count


# =============================================================================
# Route Handlers - Authentication
# =============================================================================

@reviewer_bp.route('/')
def index():
    """Redirect root to login page."""
    return redirect(url_for('reviewer.login'))


@reviewer_bp.route('/login', methods=['GET', 'POST'])
def login():
    """
    Handle reviewer login.

    GET: Display login form
    POST: Validate credentials and create session
    """
    if session.get(REVIEWER_SESSION_KEY):
        return redirect(url_for('reviewer.dashboard'))

    if request.method == 'POST':
        validate_csrf_token()
        username = request.form.get('username')
        password = request.form.get('password')

        expected_hash = users.get(username, {}).get("password_hash")
        if expected_hash and expected_hash == hash_string(password + PASSWORD_SALT):
            session[REVIEWER_SESSION_KEY] = username
            session[REVIEWER_ADMIN_KEY] = users[username].get("is_admin", False)
            return redirect(url_for('reviewer.dashboard'))

        return render_template('reviewer/login.html', error='Invalid credentials')

    return render_template('reviewer/login.html')


@reviewer_bp.route('/logout')
def logout():
    """Log out and redirect to login page."""
    clear_reviewer_session()
    return redirect(url_for('reviewer.login'))


# =============================================================================
# Route Handlers - Dashboard
# =============================================================================

@reviewer_bp.route('/dashboard')
@token_required
def dashboard(current_user):
    """Display dashboard with pending submission counts."""
    try:
        labelreq_cnt = count_pending_label_requests()
    except Exception as e:
        print(f"Error counting label requests: {e}")
        labelreq_cnt = 0

    try:
        acctdel_cnt = count_pending_account_deletion_requests()
    except Exception as e:
        print(f"Error counting account deletion requests: {e}")
        acctdel_cnt = 0

    return render_template(
        'reviewer/dashboard.html',
        user=current_user['username'],
        is_admin=current_user['is_admin'],
        solution_cnt=count_pending_solutions(),
        crackme_cnt=count_pending_items('crackme'),
        labelreq_cnt=labelreq_cnt,
        acctdel_cnt=acctdel_cnt
    )


@reviewer_bp.route('/flagvalidations')
@admin_required
def flagvalidations(current_user):
    """Show recent flag submissions and validation results to admins."""
    submissions = list(
        g_crackmesone_db.flag_submission
        .find({})
        .sort('created_at', -1)
        .limit(250)
    )
    crackme_ids = {
        item.get('crackme_hexid') for item in submissions
        if item.get('crackme_hexid')
    }
    crackme_names = {
        item['hexid']: item.get('name', 'Unnamed crackme')
        for item in g_crackmesone_db.crackme.find(
            {'hexid': {'$in': list(crackme_ids)}},
            {'hexid': 1, 'name': 1}
        )
    }
    for item in submissions:
        item['crackme_name'] = crackme_names.get(
            item.get('crackme_hexid'), 'Deleted crackme'
        )

    return render_template(
        'reviewer/flagvalidations.html',
        user=current_user['username'],
        is_admin=True,
        submissions=submissions,
    )


# =============================================================================
# Route Handlers - Review Pending Submissions
# =============================================================================

@reviewer_bp.route('/reviewsolution')
@token_required
def reviewsolution(current_user):
    """Display list of pending solutions for review."""
    solutions, error = get_pending_solutions()
    message = request.args.get('message') or error
    return render_template(
        'reviewer/reviewsolution.html',
        user=current_user['username'],
        is_admin=current_user['is_admin'],
        solutions=solutions,
        message=message
    )


@reviewer_bp.route('/viewsolution')
@token_required
def viewsolution(current_user):
    """Display details of a pending solution."""
    solution_uuid = request.args.get("solution_uuid")
    if not solution_uuid:
        return redirect(url_for('reviewer.dashboard'))

    solution, error = get_solution_details(solution_uuid)
    if error:
        return error

    return render_template(
        'reviewer/viewsolution.html',
        user=current_user['username'],
        is_admin=current_user['is_admin'],
        solution=solution
    )


@reviewer_bp.route('/reviewcrackme')
@token_required
def reviewcrackme(current_user):
    """Display list of pending crackmes for review."""
    crackmes, error = get_pending_crackmes()
    message = request.args.get('message') or error
    return render_template(
        'reviewer/reviewcrackme.html',
        user=current_user['username'],
        is_admin=current_user['is_admin'],
        crackmes=crackmes,
        message=message
    )


@reviewer_bp.route('/viewcrackme')
@token_required
def viewcrackme(current_user):
    """Display details of a pending crackme."""
    crackme_uuid = request.args.get("crackme_uuid")
    if not crackme_uuid:
        return redirect(url_for('reviewer.dashboard'))

    crackme, error = get_crackme_details(crackme_uuid)
    if error:
        return error

    return render_template(
        'reviewer/viewcrackme.html',
        user=current_user['username'],
        is_admin=current_user['is_admin'],
        crackme=crackme,
        label_groups=get_label_groups(),
        message=request.args.get('message')
    )


@reviewer_bp.route('/downloadreview')
@token_required
def downloadreview(current_user):
    """Download a pending submission file, or a crackme's private source, for review."""
    download_type = request.args.get("type")
    uuid = request.args.get("uuid")

    if download_type not in ('solution', 'crackme', 'source'):
        abort(404)

    if not is_valid_hexid(uuid):
        abort(404)

    uuid = uuid.lower()
    if download_type == 'source':
        # Source archives stay reviewer-only for the crackme's whole life, so
        # they live in their own private directory rather than tmp/.
        file_path = os.path.join(get_source_dir(), uuid)
    else:
        file_path = os.path.join(get_tmp_dir(download_type), uuid)

    if not os.path.exists(file_path):
        abort(404)

    # Get original filename from database
    if download_type == 'solution':
        doc = g_crackmesone_db.solution.find_one({'hexid': uuid})
    else:
        doc = g_crackmesone_db.crackme.find_one({'hexid': uuid})

    if not doc:
        print(f"Warning: Orphaned {download_type} file {uuid} exists on disk but not in database")

    filename_field = 'source_original_filename' if download_type == 'source' else 'original_filename'
    original_filename = (doc.get(filename_field) if doc else None) or uuid

    return send_file(
        file_path,
        as_attachment=True,
        download_name=original_filename
    )


# =============================================================================
# Route Handlers - Approve/Reject Submissions
# =============================================================================

@reviewer_bp.route('/rejectsolution', methods=['POST'])
@token_required
def rejectsolution(current_user):
    """Reject a pending solution submission."""
    validate_csrf_token()
    solution_uuid = request.form.get('uuid')
    reject_reason = request.form.get('reject_reason')

    solution_file = find_pending_solution(solution_uuid)

    if not solution_file:
        log_reviewer_operation(
            "reject_solution", current_user['username'],
            {"solution_uuid": solution_uuid, "error": "Pending solution not found"},
            False
        )
        return redirect(url_for(
            'reviewer.reviewsolution',
            message="Pending solution not found"
        ))

    success, message = reject_pending_solution(solution_file, reject_reason)

    log_reviewer_operation(
        "reject_solution", current_user['username'],
        {
            "solution_uuid": solution_uuid,
            "reject_reason": reject_reason,
            "result": message
        },
        success
    )

    return redirect(url_for('reviewer.reviewsolution', message=message))


@reviewer_bp.route('/approvesolution', methods=['POST'])
@token_required
def approvesolution(current_user):
    """Approve a pending solution submission."""
    validate_csrf_token()
    solution_uuid = request.form.get('uuid')

    solution_file = find_pending_solution(solution_uuid)

    if not solution_file:
        log_reviewer_operation(
            "approve_solution", current_user['username'],
            {"solution_uuid": solution_uuid, "error": "Pending solution not found"},
            False
        )
        return redirect(url_for(
            'reviewer.reviewsolution',
            message="Pending solution not found"
        ))

    success, message = approve_pending_solution(solution_file)

    log_reviewer_operation(
        "approve_solution", current_user['username'],
        {"solution_uuid": solution_uuid, "result": message},
        success
    )

    if success:
        solution, _ = get_solution_details(solution_uuid)
        if solution:
            notify_solution_approved(
                solution["crackme_name"],
                solution["crackme_uuid"],
                solution_uuid,
                solution["solution_author"]
            )
            # Increment solution counter
            try:
                g_crackmesone_db.crackme.update_one(
                    {"_id": ObjectId(solution["crackme_uuid"])},
                    {"$inc": {"nbsolutions": 1}}
                )
            except Exception as e:
                print(f"Error incrementing solution count: {e}")

    return redirect(url_for('reviewer.reviewsolution', message=message))


@reviewer_bp.route('/rejectcrackme', methods=['POST'])
@token_required
def rejectcrackme(current_user):
    """Reject a pending crackme submission."""
    validate_csrf_token()
    crackme_uuid = request.form.get('uuid')
    reject_reason = request.form.get('reject_reason')

    crackme_file = find_pending_file('crackme', crackme_uuid)

    if not crackme_file:
        log_reviewer_operation(
            "reject_crackme", current_user['username'],
            {"crackme_uuid": crackme_uuid, "error": "File not found"},
            False
        )
        return redirect(url_for(
            'reviewer.reviewcrackme',
            message="Crackme file not found"
        ))

    success, message = reject_pending_crackme(crackme_file, reject_reason)

    log_reviewer_operation(
        "reject_crackme", current_user['username'],
        {
            "crackme_uuid": crackme_uuid,
            "reject_reason": reject_reason,
            "result": message
        },
        success
    )

    return redirect(url_for('reviewer.reviewcrackme', message=message))


@reviewer_bp.route('/approvecrackme', methods=['POST'])
@token_required
def approvecrackme(current_user):
    """Approve a pending crackme submission."""
    validate_csrf_token()
    crackme_uuid = request.form.get('uuid')

    crackme_file = find_pending_file('crackme', crackme_uuid)

    if not crackme_file:
        log_reviewer_operation(
            "approve_crackme", current_user['username'],
            {"crackme_uuid": crackme_uuid, "error": "File not found"},
            False
        )
        return redirect(url_for(
            'reviewer.reviewcrackme',
            message="Crackme file not found"
        ))

    crackme_obj = g_crackmesone_db.crackme.find_one({
        'hexid': crackme_uuid.lower(), 'visible': False,
    })
    if not crackme_obj:
        return redirect(url_for(
            'reviewer.reviewcrackme', message="Pending crackme not found"
        ))

    info = request.form.get('info', crackme_obj.get('info', '')).strip()
    lang = request.form.get('lang', crackme_obj.get('lang', ''))
    arch = request.form.get('arch', crackme_obj.get('arch', ''))
    platform = request.form.get('platform', crackme_obj.get('platform', ''))
    if not info:
        return redirect(url_for(
            'reviewer.viewcrackme', crackme_uuid=crackme_uuid,
            message="Description is required"
        ))
    valid_classification = (
        (lang in LANG_CHOICES or lang == crackme_obj.get('lang')) and
        (arch in ARCH_CHOICES or arch == crackme_obj.get('arch')) and
        (platform in PLATFORM_CHOICES or platform == crackme_obj.get('platform'))
    )
    if not valid_classification:
        return redirect(url_for(
            'reviewer.viewcrackme', crackme_uuid=crackme_uuid,
            message="Invalid language, architecture, or platform"
        ))

    updates = {
        'info': info,
        'lang': lang,
        'arch': arch,
        'platform': platform,
        'labels': (
            normalize_labels(request.form.getlist('labels'))
            if request.form.get('labels_submitted') == '1'
            else crackme_obj.get('labels', [])
        ),
    }

    if crackme_obj.get('flag'):
        flag = normalize_flag(request.form.get('flag', crackme_obj.get('flag', '')))
        if not is_valid_flag_format(flag):
            return redirect(url_for(
                'reviewer.viewcrackme', crackme_uuid=crackme_uuid,
                message=f"Invalid flag format. {FLAG_FORMAT_HINT}"
            ))
        updates['flag'] = flag

    # Reviewers may adjust the author's proposed reward before approval. The
    # database keeps this as points / 100 in the official difficulty field.
    official_points = request.form.get('official_points', '').strip()
    if (crackme_obj.get('flag') and 'official_points' not in request.form
            and crackme_obj.get('official_difficulty')):
        official_points = str(round(crackme_obj['official_difficulty'] * 100))
    if crackme_obj.get('flag') or official_points:
        try:
            official_points = int(official_points)
        except ValueError:
            official_points = 0
        if not 100 <= official_points <= 600:
            return redirect(url_for(
                'reviewer.viewcrackme', crackme_uuid=crackme_uuid,
                message="Points must be a whole number from 100 to 600"
            ))
        updates['official_difficulty'] = official_points / 100

    g_crackmesone_db.crackme.update_one(
        {'_id': crackme_obj['_id']}, {'$set': updates}
    )
    log_reviewer_operation(
        "update_pending_crackme", current_user['username'],
        {"crackme_uuid": crackme_uuid, "fields": sorted(updates)}, True
    )

    success, message = approve_pending_crackme(crackme_file)

    log_reviewer_operation(
        "approve_crackme", current_user['username'],
        {"crackme_uuid": crackme_uuid, "result": message},
        success
    )

    if success:
        crackme, _ = get_crackme_details(crackme_uuid)
        if crackme:
            notify_crackme_approved(
                crackme["name"],
                crackme_uuid,
                crackme["author"]
            )

    return redirect(url_for('reviewer.reviewcrackme', message=message))


# =============================================================================
# Route Handlers - Labels
# =============================================================================

@reviewer_bp.route('/setlabels', methods=['POST'])
@token_required
def setlabels(current_user):
    """Override the obfuscation labels on a crackme (reviewer).

    Used both when reviewing a pending crackme and from the edit page. The
    posted ``labels`` values are filtered against the controlled vocabulary.
    """
    validate_csrf_token()
    crackme_uuid = request.form.get('uuid')
    redirect_to = request.form.get('redirect_to') or 'view'

    if not is_valid_hexid(crackme_uuid):
        return redirect(url_for('reviewer.reviewcrackme', message="Invalid crackme id"))

    labels = normalize_labels(request.form.getlist('labels'))

    crackme = g_crackmesone_db.crackme.find_one({'hexid': crackme_uuid.lower()})
    if not crackme:
        return redirect(url_for('reviewer.reviewcrackme', message="Crackme not found"))

    old_labels = crackme.get('labels', [])
    g_crackmesone_db.crackme.update_one(
        {'hexid': crackme_uuid.lower()},
        {'$set': {'labels': labels}}
    )

    log_reviewer_operation(
        "set_crackme_labels", current_user['username'],
        {"crackme_uuid": crackme_uuid, "old_labels": old_labels, "new_labels": labels},
        True
    )

    if redirect_to == 'edit':
        return redirect(url_for('reviewer.editcrackme', crackme_uuid=crackme_uuid))
    return redirect(url_for('reviewer.viewcrackme', crackme_uuid=crackme_uuid))


def _apply_label_request(label_request):
    """Apply an approved label request's add/remove sets to the crackme.

    Returns the crackme's new label list, or None if the crackme is gone.
    """
    crackme = g_crackmesone_db.crackme.find_one(
        {'hexid': label_request['crackme_hexid']}
    )
    if not crackme:
        return None

    current = list(crackme.get('labels', []))
    for label in label_request.get('add', []):
        if label not in current:
            current.append(label)
    for label in label_request.get('remove', []):
        if label in current:
            current.remove(label)

    new_labels = normalize_labels(current)
    g_crackmesone_db.crackme.update_one(
        {'hexid': label_request['crackme_hexid']},
        {'$set': {'labels': new_labels}}
    )
    return new_labels


@reviewer_bp.route('/labelrequests')
@token_required
def labelrequests(current_user):
    """List pending label change requests for review."""
    try:
        requests_list = label_requests_pending()
    except Exception as e:
        print(f"Error loading label requests: {e}")
        requests_list = []

    return render_template(
        'reviewer/labelrequests.html',
        user=current_user['username'],
        is_admin=current_user['is_admin'],
        requests=requests_list,
        message=request.args.get('message')
    )


@reviewer_bp.route('/approvelabelrequest', methods=['POST'])
@token_required
def approvelabelrequest(current_user):
    """Approve a label change request and apply it to the crackme."""
    validate_csrf_token()
    req_hexid = request.form.get('uuid')

    try:
        label_request = label_request_by_hexid(req_hexid)
    except ErrNoResult:
        return redirect(url_for('reviewer.labelrequests', message="Request not found"))

    if label_request.get('status') != 'pending':
        return redirect(url_for('reviewer.labelrequests', message="Request already handled"))

    new_labels = _apply_label_request(label_request)
    if new_labels is None:
        # Crackme no longer exists; close the request as rejected.
        label_request_set_status(req_hexid, STATUS_REJECTED, current_user['username'])
        return redirect(url_for('reviewer.labelrequests', message="Crackme not found; request closed"))

    label_request_set_status(req_hexid, STATUS_APPROVED, current_user['username'])

    log_reviewer_operation(
        "approve_label_request", current_user['username'],
        {"request": req_hexid, "crackme": label_request['crackme_hexid'], "new_labels": new_labels},
        True
    )

    try:
        send_user_notification(
            label_request['requester'],
            f"Your label change request for '<a href=\"/crackme/{label_request['crackme_hexid']}\">"
            f"{html_escape(label_request['crackme_name'])}</a>' has been approved."
        )
    except Exception as e:
        print(f"Notification error: {e}")

    return redirect(url_for('reviewer.labelrequests', message="Request approved"))


@reviewer_bp.route('/rejectlabelrequest', methods=['POST'])
@token_required
def rejectlabelrequest(current_user):
    """Reject a label change request."""
    validate_csrf_token()
    req_hexid = request.form.get('uuid')
    reject_reason = request.form.get('reject_reason')

    try:
        label_request = label_request_by_hexid(req_hexid)
    except ErrNoResult:
        return redirect(url_for('reviewer.labelrequests', message="Request not found"))

    if label_request.get('status') != 'pending':
        return redirect(url_for('reviewer.labelrequests', message="Request already handled"))

    label_request_set_status(req_hexid, STATUS_REJECTED, current_user['username'])

    log_reviewer_operation(
        "reject_label_request", current_user['username'],
        {"request": req_hexid, "crackme": label_request['crackme_hexid'], "reason": reject_reason},
        True
    )

    try:
        notif = (f"Your label change request for '<a href=\"/crackme/{label_request['crackme_hexid']}\">"
                 f"{html_escape(label_request['crackme_name'])}</a>' has been rejected.")
        if reject_reason:
            notif += f" Reason: {html_escape(reject_reason)}"
        send_user_notification(label_request['requester'], notif)
    except Exception as e:
        print(f"Notification error: {e}")

    return redirect(url_for('reviewer.labelrequests', message="Request rejected"))


# =============================================================================
# Route Handlers - Account Deletion Requests
# =============================================================================

def send_account_deleted_email(email, username):
    """Email a user confirming their account has been deleted.

    Best-effort: returns True on success, False otherwise. Never raises.
    """
    if not email:
        return False

    subject = "Your crackmes.one account has been deleted"
    body = (
        f"Hello {username},\n\n"
        "As you requested, your crackmes.one account and all of its associated "
        "data (crackmes, writeups, comments, and ratings) have been permanently "
        "deleted.\n\n"
        "If you did not request this, or you believe this was a mistake, please "
        "reply to this email or contact us at crackmesone@gmail.com.\n\n"
        "Thanks for having been part of the community.\n"
        "- The crackmes.one team"
    )
    try:
        return send_email(email, subject, body)
    except Exception as e:
        print(f"Error sending account deletion email: {e}")
        return False


@reviewer_bp.route('/accountdeletionrequests')
@token_required
def accountdeletionrequests(current_user):
    """List pending account deletion requests for review."""
    try:
        requests_list = account_deletion_requests_pending()
    except Exception as e:
        print(f"Error loading account deletion requests: {e}")
        requests_list = []

    return render_template(
        'reviewer/accountdeletionrequests.html',
        user=current_user['username'],
        is_admin=current_user['is_admin'],
        requests=requests_list,
        message=request.args.get('message')
    )


@reviewer_bp.route('/approveaccountdeletion', methods=['POST'])
@admin_required
def approveaccountdeletion(current_user):
    """Preview and approve an account deletion request (admin only).

    Approval is a two-step flow that mirrors the manual delete-user tool: the
    first POST resolves the target account and shows a full preview of what
    deletion would remove; a second POST (``action=confirm_delete``) performs
    the irreversible deletion.
    """
    validate_csrf_token()
    req_hexid = request.form.get('uuid')
    action = request.form.get('action', 'preview')

    try:
        del_request = account_deletion_request_by_hexid(req_hexid)
    except ErrNoResult:
        return redirect(url_for('reviewer.accountdeletionrequests', message="Request not found"))

    if del_request.get('status') != 'pending':
        return redirect(url_for('reviewer.accountdeletionrequests', message="Request already handled"))

    username = del_request.get('requester')
    email = del_request.get('email', '')

    # The stored email is what the account had when the request was made; fall
    # back to the current account email so deletion still targets the right user.
    delete_email = email
    if username:
        user = g_crackmesone_db.user.find_one({'name': username})
        if user and user.get('email'):
            delete_email = user['email']
            email = email or user['email']

    if not delete_email:
        return redirect(url_for(
            'reviewer.accountdeletionrequests',
            message="Request has no email on file; cannot delete"
        ))

    if action != 'confirm_delete':
        # Step 1: show the same deletion impact preview the manual delete-user
        # tool shows, so the admin sees exactly what approval will remove.
        preview_data, error = preview_user_deletion(delete_email)
        if error:
            return redirect(url_for('reviewer.accountdeletionrequests', message=error))
        return render_template(
            'reviewer/approveaccountdeletion.html',
            user=current_user['username'],
            is_admin=current_user['is_admin'],
            req=del_request,
            preview=preview_data,
        )

    # Step 2: admin confirmed the preview -- perform the irreversible deletion.
    result = delete_user_account(delete_email, admin_username=current_user['username'])
    success = "successful" in result.lower()

    log_reviewer_operation(
        "approve_account_deletion", current_user['username'],
        {"request": req_hexid, "user": username, "email": delete_email, "result": result},
        success
    )

    if not success:
        return redirect(url_for('reviewer.accountdeletionrequests', message=result))

    account_deletion_request_set_status(req_hexid, STATUS_APPROVED, current_user['username'])

    email_sent = send_account_deleted_email(email, username)

    msg = f"Account '{username}' deleted."
    msg += " Confirmation email sent." if email_sent else " (Confirmation email not sent.)"
    return redirect(url_for('reviewer.accountdeletionrequests', message=msg))


@reviewer_bp.route('/rejectaccountdeletion', methods=['POST'])
@token_required
def rejectaccountdeletion(current_user):
    """Reject an account deletion request."""
    validate_csrf_token()
    req_hexid = request.form.get('uuid')
    reject_reason = request.form.get('reject_reason')

    try:
        del_request = account_deletion_request_by_hexid(req_hexid)
    except ErrNoResult:
        return redirect(url_for('reviewer.accountdeletionrequests', message="Request not found"))

    if del_request.get('status') != 'pending':
        return redirect(url_for('reviewer.accountdeletionrequests', message="Request already handled"))

    account_deletion_request_set_status(req_hexid, STATUS_REJECTED, current_user['username'])

    log_reviewer_operation(
        "reject_account_deletion", current_user['username'],
        {"request": req_hexid, "user": del_request.get('requester'), "reason": reject_reason},
        True
    )

    try:
        notif = "Your account deletion request has been declined."
        if reject_reason:
            notif += f" Reason: {html_escape(reject_reason)}"
        notif += " If you still wish to delete your account, please contact crackmesone@gmail.com."
        send_user_notification(del_request['requester'], notif)
    except Exception as e:
        print(f"Notification error: {e}")

    return redirect(url_for('reviewer.accountdeletionrequests', message="Request rejected"))


# =============================================================================
# Route Handlers - Admin: Delete Approved Content
# =============================================================================

@reviewer_bp.route('/deletesolution', methods=['GET', 'POST'])
@admin_required
def deletesolution(current_user):
    """Delete an already-approved solution (admin only)."""
    message = None
    if request.method == 'POST':
        validate_csrf_token()
        solution_uuid = request.form.get('solution_uuid')
        message = delete_approved_solution(solution_uuid)

        log_reviewer_operation(
            "delete_solution_admin", current_user['username'],
            {"solution_uuid": solution_uuid, "result": message},
            "deleted" in message.lower()
        )

    return render_template(
        'reviewer/delsolution.html',
        user=current_user['username'],
        is_admin=current_user['is_admin'],
        message=message
    )


@reviewer_bp.route('/deletecrackme', methods=['GET', 'POST'])
@admin_required
def deletecrackme(current_user):
    """Delete an already-approved crackme (admin only)."""
    message = None
    if request.method == 'POST':
        validate_csrf_token()
        crackme_uuid = request.form.get('crackme_uuid')
        message = delete_approved_crackme(crackme_uuid)

        log_reviewer_operation(
            "delete_crackme_admin", current_user['username'],
            {"crackme_uuid": crackme_uuid, "result": message},
            "deleted" in message.lower()
        )

    return render_template(
        'reviewer/delcrackme.html',
        user=current_user['username'],
        is_admin=current_user['is_admin'],
        message=message
    )


@reviewer_bp.route('/editcrackme', methods=['GET', 'POST'])
@admin_required
def editcrackme(current_user):
    """Edit every field of a crackme, approved or still pending (admin only).

    This is the one place a crackme can be corrected after the fact: metadata,
    labels, the binary, and everything auto-validation depends on -- the flag,
    the private source archive and the official difficulty that fixes what a
    solve is worth. Difficulty in particular used to be settable only while
    approving, which left a typo unfixable once the crackme was live.
    """
    message = None
    error = None
    crackme = None

    crackme_uuid = request.args.get('crackme_uuid') or request.form.get('crackme_uuid')

    if request.method == 'POST' and crackme_uuid and ObjectId.is_valid(crackme_uuid):
        validate_csrf_token()
        crackme_obj = g_crackmesone_db.crackme.find_one({"_id": ObjectId(crackme_uuid)})

        if not crackme_obj:
            error = "Crackme not found"
        else:
            error, message = _apply_crackme_edit(current_user, crackme_obj, request)

    # Load crackme for display
    if crackme_uuid and ObjectId.is_valid(crackme_uuid):
        crackme_obj = g_crackmesone_db.crackme.find_one({
            "_id": ObjectId(crackme_uuid)
        })
        if crackme_obj:
            crackme = {
                "hexid": crackme_obj['hexid'],
                "name": crackme_obj.get('name', ''),
                "info": crackme_obj.get('info', ''),
                "lang": crackme_obj.get('lang', ''),
                "arch": crackme_obj.get('arch', ''),
                "platform": crackme_obj.get('platform', ''),
                "author": crackme_obj.get('author', ''),
                "labels": crackme_obj.get('labels', []),
                "visible": crackme_obj.get('visible', False),
                "difficulty": crackme_obj.get('difficulty', 0),
                "official_difficulty": crackme_obj.get('official_difficulty'),
                # Reviewer-only fields; no public view renders either of these.
                "flag": crackme_obj.get('flag') or '',
                "source_original_filename": crackme_obj.get('source_original_filename') or ''
            }
        elif not error:
            error = "Crackme not found"

    return render_template(
        'reviewer/editcrackme.html',
        user=current_user['username'],
        is_admin=current_user['is_admin'],
        crackme=crackme,
        message=message,
        error=error,
        flag_format_hint=FLAG_FORMAT_HINT,
        label_groups=get_label_groups()
    )


def _apply_crackme_edit(current_user, crackme_obj, request):
    """Apply a submitted crackme edit.

    Returns:
        Tuple of (error, message), either of which may be None.
    """
    crackme_uuid = crackme_obj['hexid']

    # Metadata (the crackme's name is not edited here)
    updates = {
        'info': request.form.get('info', '').strip(),
        'lang': request.form.get('lang', ''),
        'arch': request.form.get('arch', ''),
        'platform': request.form.get('platform', ''),
        'labels': normalize_labels(request.form.getlist('labels')),
    }
    notify_author = request.form.get('notify_author') == 'on'

    # Official points are stored as points / 100 in official_difficulty. An
    # empty value clears the override and falls back to the community rating.
    official_points = request.form.get('official_points', '').strip()
    if official_points:
        try:
            official_points = int(official_points)
        except ValueError:
            return "Points must be a whole number from 100 to 600", None
        if not 100 <= official_points <= 600:
            return "Points must be a whole number from 100 to 600", None
        updates['official_difficulty'] = official_points / 100
    else:
        updates['official_difficulty'] = None

    # Flag. Clearing it turns auto-validation off; existing solves and the
    # points they carry are left alone, since they were earned fairly.
    if request.form.get('remove_flag') == 'on':
        updates['flag'] = None
    else:
        flag = normalize_flag(request.form.get('flag', ''))
        if flag and not is_valid_flag_format(flag):
            return f"Invalid flag format. {FLAG_FORMAT_HINT}", None
        updates['flag'] = flag or None

    # Replacement source archive (reviewer-only, never published)
    source_data = None
    source_file = request.files.get('source_file')
    if source_file and source_file.filename:
        source_data = source_file.read()
        if is_unsupported_archive(source_data):
            return "Source archive must be a ZIP (RAR/tar are not supported)", None
        if is_archive_password_protected(source_data):
            return "Source archive must not be password-protected", None
        updates['source_original_filename'] = secure_filename(source_file.filename) or "source"

    changes = _describe_crackme_changes(crackme_obj, updates)
    if source_data is not None:
        changes.append("source archive replaced")

    g_crackmesone_db.crackme.update_one(
        {"_id": crackme_obj['_id']}, {"$set": updates}
    )

    if source_data is not None:
        try:
            os.makedirs(get_source_dir(), exist_ok=True)
            with open(os.path.join(get_source_dir(), crackme_uuid), 'wb') as f:
                f.write(source_data)
        except OSError as e:
            return f"Failed to save source archive: {e}", None

    error = None
    replaced, replace_error = _replace_crackme_file(crackme_obj, request)
    if replaced:
        changes.append("file replaced")
    if replace_error:
        error = replace_error

    if not changes:
        return error, "No changes were made"

    log_reviewer_operation(
        "edit_crackme_admin", current_user['username'],
        {
            "crackme_uuid": crackme_uuid,
            "crackme_name": crackme_obj.get('name'),
            "changes": changes
        },
        True
    )

    if notify_author and not error:
        try:
            change_summary = ", ".join(changes[:3])
            if len(changes) > 3:
                change_summary += f" and {len(changes) - 3} more"
            send_user_notification(
                crackme_obj['author'],
                f"Your crackme '<a href=\"/crackme/{crackme_uuid}\">{html_escape(crackme_obj.get('name'))}</a>' has been updated by an admin: {html_escape(change_summary)}"
            )
        except Exception as e:
            print(f"Notification error: {e}")

    if error:
        return error, None
    return None, f"Crackme '{crackme_obj.get('name')}' updated successfully"


def _describe_crackme_changes(crackme_obj, updates):
    """Summarise an edit for the operation log and the author's notification.

    The flag is reported as changed but never quoted: the log is mirrored to a
    Discord channel, which is one more place a live flag doesn't need to be.
    """
    labels = ('description', 'language', 'arch', 'platform', 'labels',
              'official difficulty')
    fields = ('info', 'lang', 'arch', 'platform', 'labels', 'official_difficulty')

    changes = []
    for label, field in zip(labels, fields):
        old, new = crackme_obj.get(field), updates[field]
        if field == 'labels':
            if sorted(old or []) != sorted(new):
                changes.append(f"labels: {old or []} -> {new}")
        elif old != new:
            if field == 'info':
                changes.append("description updated")
            else:
                changes.append(f"{label}: '{old}' -> '{new}'")

    old_flag, new_flag = crackme_obj.get('flag'), updates['flag']
    if old_flag != new_flag:
        if not new_flag:
            changes.append("flag removed (auto-validation off)")
        elif not old_flag:
            changes.append("flag set (auto-validation on)")
        else:
            changes.append("flag changed")

    return changes


def _replace_crackme_file(crackme_obj, request):
    """Replace the downloadable crackme archive, if a new file was uploaded.

    Returns:
        Tuple of (replaced: bool, error: str or None).
    """
    file = request.files.get('file')
    if not file or not file.filename:
        return False, None

    file_data = file.read()
    if not file_data:
        return False, None

    safe_filename = _safe_archive_filename(file.filename)
    tmp_dir = os.path.join(CRACKMESONE_DIR, 'tmp')
    os.makedirs(tmp_dir, exist_ok=True)
    fd, temp_path = tempfile.mkstemp(
        prefix=f"replace_{crackme_obj['hexid']}_",
        suffix=f"_{safe_filename}",
        dir=tmp_dir,
    )
    try:
        with os.fdopen(fd, 'wb') as staged:
            staged.write(file_data)
    except Exception:
        if os.path.exists(temp_path):
            os.remove(temp_path)
        raise

    try:
        dest_path = os.path.join(get_static_dir('crackme'), crackme_obj['hexid'])
        fd, new_zip = tempfile.mkstemp(
            prefix=f"replace_{crackme_obj['hexid']}_",
            suffix=".zip",
            dir=os.path.dirname(dest_path),
        )
        os.close(fd)
        os.remove(new_zip)
        try:
            success, zip_error = create_password_protected_zip(
                temp_path, new_zip[:-4], safe_filename
            )
            if not success:
                return False, f"Failed to replace file: {zip_error}"
            os.replace(new_zip, dest_path + ".zip")
            return True, None
        finally:
            if os.path.exists(new_zip):
                os.remove(new_zip)
    finally:
        if os.path.exists(temp_path):
            try:
                os.remove(temp_path)
            except OSError:
                pass


@reviewer_bp.route('/delcomment', methods=['GET', 'POST'])
@admin_required
def delcomment(current_user):
    """Manage comments on a crackme - delete or toggle spoiler (admin only)."""
    crackme_uuid = None
    error = None

    if request.method == 'POST':
        validate_csrf_token()
        crackme_uuid = request.form.get('crackme_uuid')
        comment_uuid = request.form.get('comment_uuid')
        action = request.form.get('action')

        if action == 'delete' and comment_uuid:
            comment = g_crackmesone_db.comment.find_one({
                "_id": ObjectId(comment_uuid)
            })
            comment_hexid = comment.get("crackmehexid") if comment else None

            result = g_crackmesone_db.comment.delete_one({
                "_id": ObjectId(comment_uuid)
            })

            # Decrement counter
            if result.deleted_count > 0 and comment_hexid:
                try:
                    g_crackmesone_db.crackme.update_one(
                        {"_id": ObjectId(comment_hexid)},
                        {"$inc": {"nbcomments": -1}}
                    )
                except Exception as e:
                    print(f"Error decrementing comment count: {e}")

            log_reviewer_operation(
                "delete_comment", current_user['username'],
                {
                    "comment_uuid": comment_uuid,
                    "crackme_uuid": crackme_uuid,
                    "deleted_count": result.deleted_count
                },
                bool(result.deleted_count)
            )

            if not result.deleted_count:
                error = "Failed to delete comment"

        elif action == 'toggle_spoiler' and comment_uuid:
            comment = g_crackmesone_db.comment.find_one({
                "_id": ObjectId(comment_uuid)
            })

            if comment:
                current_spoiler = comment.get('spoiler', False)
                new_spoiler = not current_spoiler

                g_crackmesone_db.comment.update_one(
                    {"_id": ObjectId(comment_uuid)},
                    {"$set": {"spoiler": new_spoiler}}
                )

                log_reviewer_operation(
                    "toggle_comment_spoiler", current_user['username'],
                    {
                        "comment_uuid": comment_uuid,
                        "crackme_uuid": crackme_uuid,
                        "new_spoiler_status": new_spoiler
                    },
                    True
                )
            else:
                error = "Comment not found"
    else:
        crackme_uuid = request.args.get("crackme_uuid")

    # Load comments for display
    comments = None
    if crackme_uuid:
        if ObjectId.is_valid(crackme_uuid):
            crackme = g_crackmesone_db.crackme.find_one({
                "_id": ObjectId(crackme_uuid)
            })
            if crackme:
                comments = [
                    {
                        'comment_uuid': str(c["_id"]),
                        'author': c["author"],
                        'content': c["info"],
                        'spoiler': c.get("spoiler", False)
                    }
                    for c in g_crackmesone_db.comment.find({
                        'crackmehexid': crackme_uuid
                    })
                ]
            else:
                error = "Crackme not found"
        else:
            error = "Wrong crackme UUID"

    return render_template(
        'reviewer/delcomment.html',
        user=current_user['username'],
        is_admin=current_user['is_admin'],
        comments=comments,
        crackme_uuid=crackme_uuid,
        error=error
    )


# =============================================================================
# Route Handlers - Admin: User Management
# =============================================================================

@reviewer_bp.route('/resetuserpassword', methods=['GET', 'POST'])
@admin_required
def resetuserpassword(current_user):
    """Reset a main site user's password (admin only)."""
    message = None
    if request.method == 'POST':
        validate_csrf_token()
        user_email = request.form.get('user_email')
        message = reset_user_password(user_email)

        log_reviewer_operation(
            "reset_user_password", current_user['username'],
            {
                "target_user_email": user_email,
                "result": "success" if "successful" in message.lower() else "failed"
            },
            "successful" in message.lower()
        )

    return render_template(
        'reviewer/resetuserpassword.html',
        user=current_user['username'],
        is_admin=current_user['is_admin'],
        message=message
    )


@reviewer_bp.route('/lookupuser', methods=['GET', 'POST'])
@admin_required
def lookupuser(current_user):
    """Look up main site user information (admin only)."""
    user_info = None
    message = None
    show_all = False
    all_data = None

    if request.method == 'POST':
        validate_csrf_token()
        search_query = request.form.get('search_query', '').strip()
        show_all = request.form.get('show_all') == '1'

        if search_query:
            user = find_user_by_email_or_name(search_query)

            if user:
                username = user.get("name")
                db = g_crackmesone_db

                # Extract registration time from ObjectId
                registration_time = None
                if user.get("_id"):
                    try:
                        registration_time = user["_id"].generation_time
                    except Exception:
                        pass

                user_info = {
                    'username': username,
                    'email': user.get("email"),
                    'is_admin': user.get("is_admin", False),
                    'registration_time': registration_time,
                    'crackmes_count': db.crackme.count_documents({"author": username}),
                    'solutions_count': db.solution.count_documents({"author": username}),
                    'comments_count': db.comment.count_documents({"author": username}),
                    'difficulty_ratings_count': db.rating_difficulty.count_documents({
                        "author": username
                    }),
                    'quality_ratings_count': db.rating_quality.count_documents({
                        "author": username
                    }),
                    'notifications_count': db.notifications.count_documents({
                        "user": username
                    })
                }

                # Fetch all detailed data if requested
                if show_all:
                    all_data = _fetch_all_user_data(db, username)

                log_reviewer_operation(
                    "lookup_user", current_user['username'],
                    {"search_query": search_query, "found_user": username,
                     "show_all": show_all},
                    True
                )
            else:
                message = f"No user found with email or username: {search_query}"
                log_reviewer_operation(
                    "lookup_user", current_user['username'],
                    {"search_query": search_query, "result": "not_found"},
                    False
                )
        else:
            message = "Please enter an email or username to search."

    return render_template(
        'reviewer/lookupuser.html',
        user=current_user['username'],
        is_admin=current_user['is_admin'],
        user_info=user_info,
        message=message,
        show_all=show_all,
        all_data=all_data
    )


def _fetch_all_user_data(db, username):
    """Fetch all detailed data for a user.

    Args:
        db: Database connection
        username: Username to fetch data for

    Returns:
        Dictionary containing all user data with URLs
    """
    # Fetch crackmes
    crackmes_raw = list(db.crackme.find(
        {"author": username},
        {"hexid": 1, "name": 1, "visible": 1, "created_at": 1}
    ).sort("created_at", -1))

    crackmes = []
    for cm in crackmes_raw:
        crackmes.append({
            "hexid": cm.get("hexid"),
            "name": cm.get("name"),
            "visible": cm.get("visible", False),
            "date": cm.get("created_at")
        })

    # Fetch solutions with crackme info
    solutions_raw = list(db.solution.find(
        {"author": username},
        {"hexid": 1, "crackmeid": 1, "visible": 1, "created_at": 1}
    ).sort("created_at", -1))

    solutions = []
    for sol in solutions_raw:
        crackme = db.crackme.find_one(
            {"_id": sol.get("crackmeid")},
            {"hexid": 1, "name": 1}
        )
        solutions.append({
            "hexid": sol.get("hexid"),
            "crackme_hexid": crackme.get("hexid") if crackme else None,
            "crackme_name": crackme.get("name") if crackme else "Unknown",
            "visible": sol.get("visible", False),
            "date": sol.get("created_at")
        })

    # Fetch comments with crackme info
    comments_raw = list(db.comment.find(
        {"author": username},
        {"crackmehexid": 1, "info": 1, "created_at": 1}
    ).sort("created_at", -1))

    comments = []
    for comm in comments_raw:
        crackme = db.crackme.find_one(
            {"hexid": comm.get("crackmehexid")},
            {"name": 1}
        )
        comment_text = comm.get("info", "")
        comments.append({
            "crackme_hexid": comm.get("crackmehexid"),
            "crackme_name": crackme.get("name") if crackme else "Unknown",
            "comment": comment_text[:100] + ("..." if len(comment_text) > 100 else ""),
            "date": comm.get("created_at")
        })

    # Fetch difficulty ratings with crackme info
    diff_ratings_raw = list(db.rating_difficulty.find(
        {"author": username},
        {"crackmehexid": 1, "rating": 1, "created_at": 1}
    ).sort("created_at", -1))

    diff_ratings = []
    for rating in diff_ratings_raw:
        crackme = db.crackme.find_one(
            {"hexid": rating.get("crackmehexid")},
            {"name": 1}
        )
        diff_ratings.append({
            "crackme_hexid": rating.get("crackmehexid"),
            "crackme_name": crackme.get("name") if crackme else "Unknown",
            "value": rating.get("rating"),
            "date": rating.get("created_at")
        })

    # Fetch quality ratings with crackme info
    qual_ratings_raw = list(db.rating_quality.find(
        {"author": username},
        {"crackmehexid": 1, "rating": 1, "created_at": 1}
    ).sort("created_at", -1))

    qual_ratings = []
    for rating in qual_ratings_raw:
        crackme = db.crackme.find_one(
            {"hexid": rating.get("crackmehexid")},
            {"name": 1}
        )
        qual_ratings.append({
            "crackme_hexid": rating.get("crackmehexid"),
            "crackme_name": crackme.get("name") if crackme else "Unknown",
            "value": rating.get("rating"),
            "date": rating.get("created_at")
        })

    # Fetch all notifications (no limit)
    notifications = list(db.notifications.find(
        {"user": username},
        {"text": 1, "time": 1, "seen": 1}
    ).sort("time", -1))

    return {
        "crackmes": crackmes,
        "solutions": solutions,
        "comments": comments,
        "difficulty_ratings": diff_ratings,
        "quality_ratings": qual_ratings,
        "notifications": notifications
    }


@reviewer_bp.route('/deleteuser', methods=['GET', 'POST'])
@admin_required
def deleteuser(current_user):
    """Delete a main site user account (admin only)."""
    message = None
    preview_data = None

    if request.method == 'POST':
        validate_csrf_token()
        action = request.form.get('action')
        user_email = request.form.get('user_email', '').strip()
        confirm_email = request.form.get('confirm_email', '').strip()

        if action == 'preview':
            if user_email and confirm_email:
                if user_email.lower() == confirm_email.lower():
                    preview_data, error = preview_user_deletion(user_email)
                    if error:
                        message = error
                else:
                    message = "Error: Email addresses do not match."
            else:
                message = "Error: Both email fields are required."

        elif action == 'confirm_delete':
            user_email = request.form.get('confirmed_email', '').strip()
            if user_email:
                message = delete_user_account(
                    user_email,
                    admin_username=current_user['username']
                )
            else:
                message = "Error: User email not found. Please start over."

    return render_template(
        'reviewer/deleteuser.html',
        user=current_user['username'],
        is_admin=current_user['is_admin'],
        message=message,
        preview=preview_data
    )


# =============================================================================
# Route Handlers - Admin: Reviewer Management
# =============================================================================

@reviewer_bp.route('/managereviewers', methods=['GET', 'POST'])
@admin_required
def managereviewers(current_user):
    """Manage reviewer accounts (admin only)."""
    global users
    message = None

    if request.method == 'POST':
        validate_csrf_token()
        action = request.form.get('action')

        if action == 'add':
            message = _handle_add_reviewer(current_user)
        elif action == 'delete':
            message = _handle_delete_reviewer(current_user)
        elif action == 'toggle_admin':
            message = _handle_toggle_admin(current_user)
        elif action == 'change_password':
            message = _handle_change_password(current_user)

    # Prepare reviewer list
    reviewers = sorted([
        {
            'username': username,
            'is_admin': info.get('is_admin', False),
            'is_current_user': username == current_user['username']
        }
        for username, info in users.items()
    ], key=lambda x: x['username'])

    return render_template(
        'reviewer/managereviewers.html',
        user=current_user['username'],
        is_admin=current_user['is_admin'],
        reviewers=reviewers,
        message=message
    )


def _handle_add_reviewer(current_user):
    """Handle adding a new reviewer account."""
    new_username = request.form.get('new_username', '').strip()
    new_password = request.form.get('new_password', '').strip()
    is_admin = request.form.get('is_admin') == 'on'

    if not new_username or not new_password:
        return "Error: Username and password are required."
    if new_username in users:
        return f"Error: Reviewer '{new_username}' already exists."

    users[new_username] = {
        "password_hash": hash_string(new_password + PASSWORD_SALT),
        "is_admin": is_admin
    }

    try:
        save_users()
        log_reviewer_operation(
            "add_reviewer", current_user['username'],
            {"new_reviewer": new_username, "is_admin": is_admin},
            True
        )
        return f"Success: Reviewer '{new_username}' added successfully."
    except Exception as e:
        del users[new_username]
        return f"Error saving to file: {str(e)}"


def _handle_delete_reviewer(current_user):
    """Handle deleting a reviewer account."""
    username = request.form.get('username_to_delete')

    if not username:
        return "Error: No username specified for deletion."
    if username == current_user['username']:
        return "Error: You cannot delete your own account."
    if username not in users:
        return f"Error: Reviewer '{username}' not found."

    deleted_info = users[username]
    del users[username]

    try:
        save_users()
        log_reviewer_operation(
            "delete_reviewer", current_user['username'],
            {
                "deleted_reviewer": username,
                "was_admin": deleted_info.get('is_admin', False)
            },
            True
        )
        return f"Success: Reviewer '{username}' deleted successfully."
    except Exception as e:
        users[username] = deleted_info
        return f"Error saving to file: {str(e)}"


def _handle_toggle_admin(current_user):
    """Handle toggling a reviewer's admin status."""
    username = request.form.get('username_to_toggle')

    if not username:
        return "Error: No username specified."
    if username == current_user['username']:
        return "Error: You cannot modify your own admin status."
    if username not in users:
        return f"Error: Reviewer '{username}' not found."

    old_status = users[username].get('is_admin', False)
    users[username]['is_admin'] = not old_status
    new_status = users[username]['is_admin']

    try:
        save_users()
        status_text = "admin" if new_status else "regular reviewer"
        log_reviewer_operation(
            "toggle_reviewer_admin", current_user['username'],
            {
                "target_reviewer": username,
                "old_status": old_status,
                "new_status": new_status
            },
            True
        )
        return f"Success: '{username}' is now a {status_text}."
    except Exception as e:
        users[username]['is_admin'] = old_status
        return f"Error saving to file: {str(e)}"


def _handle_change_password(current_user):
    """Handle changing a reviewer's password."""
    username = request.form.get('username_to_change')
    new_password = request.form.get('change_password', '').strip()

    if not username:
        return "Error: No username specified."
    if not new_password:
        return "Error: New password cannot be empty."
    if username not in users:
        return f"Error: Reviewer '{username}' not found."

    users[username]['password_hash'] = hash_string(new_password + PASSWORD_SALT)

    try:
        save_users()
        log_reviewer_operation(
            "change_reviewer_password", current_user['username'],
            {"target_reviewer": username},
            True
        )
        return f"Success: Password changed for '{username}'."
    except Exception as e:
        return f"Error saving to file: {str(e)}"


# =============================================================================
# Site Archive
# =============================================================================

import threading
from flask import jsonify

ARCHIVE_DIR = os.path.join(CRACKMESONE_DIR, 'archive')
ARCHIVE_STATUS_FILE = os.path.join(ARCHIVE_DIR, 'status.json')

# Lock for thread-safe status file access
_archive_lock = threading.Lock()


def get_archive_status():
    """Get current archive creation status."""
    if not os.path.exists(ARCHIVE_STATUS_FILE):
        return {'status': 'idle'}

    try:
        with open(ARCHIVE_STATUS_FILE, 'r') as f:
            return json.load(f)
    except Exception:
        return {'status': 'idle'}


def set_archive_status(status, **kwargs):
    """Set archive creation status."""
    os.makedirs(ARCHIVE_DIR, exist_ok=True)
    data = {'status': status, 'updated_at': datetime.datetime.now().isoformat()}
    data.update(kwargs)

    with _archive_lock:
        with open(ARCHIVE_STATUS_FILE, 'w') as f:
            json.dump(data, f)
            f.flush()
            os.fsync(f.fileno())


def clear_archive_status():
    """Clear archive status file."""
    if os.path.exists(ARCHIVE_STATUS_FILE):
        try:
            os.remove(ARCHIVE_STATUS_FILE)
        except Exception:
            pass


def get_archive_list():
    """Get list of existing archives with metadata."""
    archives = []
    if not os.path.exists(ARCHIVE_DIR):
        return archives

    for filename in os.listdir(ARCHIVE_DIR):
        if filename.startswith('crackmesone_') and filename.endswith('.zip'):
            filepath = os.path.join(ARCHIVE_DIR, filename)
            stat = os.stat(filepath)
            archives.append({
                'filename': filename,
                'size': stat.st_size,
                'size_mb': round(stat.st_size / (1024 * 1024), 2),
                'created': datetime.datetime.fromtimestamp(stat.st_mtime)
            })

    # Sort by creation time, newest first
    archives.sort(key=lambda x: x['created'], reverse=True)
    return archives


def create_site_archive_background(requesting_user):
    """Create a full archive of the site in a background thread.

    Updates status file as it progresses.
    """
    import zipfile
    from app.services.database import get_db

    # Create archive directory if it doesn't exist
    os.makedirs(ARCHIVE_DIR, exist_ok=True)

    # Generate timestamp for folder name
    timestamp = datetime.datetime.now().strftime('%Y%m%d_%H%M%S')
    archive_name = f'crackmesone_{timestamp}'
    archive_folder = os.path.join(ARCHIVE_DIR, archive_name)

    try:
        set_archive_status('running', step='Initializing...')

        # Create the archive folder structure
        os.makedirs(archive_folder, exist_ok=True)
        os.makedirs(os.path.join(archive_folder, 'database'), exist_ok=True)

        # Get fresh database connection for this thread
        db = get_db()
        if db is None:
            raise RuntimeError("Database connection not available")

        # Dump database tables as JSON first (excluding user info)
        set_archive_status('running', step='Exporting crackmes database...')
        crackmes = list(db.crackme.find({}))
        for c in crackmes:
            # Flags are reviewer-only secrets and are not part of the public
            # site archive. Omit the key entirely rather than exporting a
            # placeholder value.
            c.pop('flag', None)
            c['_id'] = str(c['_id'])
        with open(os.path.join(archive_folder, 'database', 'crackmes.json'), 'w') as f:
            json.dump(crackmes, f, indent=2, default=str)

        set_archive_status('running', step='Exporting solutions database...')
        solutions = list(db.solution.find({}))
        for s in solutions:
            s['_id'] = str(s['_id'])
            if 'crackmeid' in s:
                s['crackmeid'] = str(s['crackmeid'])
        with open(os.path.join(archive_folder, 'database', 'solutions.json'), 'w') as f:
            json.dump(solutions, f, indent=2, default=str)

        set_archive_status('running', step='Exporting comments database...')
        comments = list(db.comment.find({}))
        for c in comments:
            c['_id'] = str(c['_id'])
        with open(os.path.join(archive_folder, 'database', 'comments.json'), 'w') as f:
            json.dump(comments, f, indent=2, default=str)

        # Copy crackme files
        set_archive_status('running', step='Copying crackme files...')
        crackme_src = os.path.join(CRACKMESONE_DIR, 'static', 'crackme')
        crackme_dst = os.path.join(archive_folder, 'crackme')
        if os.path.exists(crackme_src):
            shutil.copytree(crackme_src, crackme_dst)

        # Copy solution files
        set_archive_status('running', step='Copying solution files...')
        solution_src = os.path.join(CRACKMESONE_DIR, 'static', 'solution')
        solution_dst = os.path.join(archive_folder, 'solution')
        if os.path.exists(solution_src):
            shutil.copytree(solution_src, solution_dst)

        # Create zip archive
        set_archive_status('running', step='Creating zip archive...')
        zip_filename = f'{archive_name}.zip'
        zip_filepath = os.path.join(ARCHIVE_DIR, zip_filename)

        with zipfile.ZipFile(zip_filepath, 'w', zipfile.ZIP_DEFLATED) as zipf:
            for root, dirs, files in os.walk(archive_folder):
                for file in files:
                    file_path = os.path.join(root, file)
                    arcname = os.path.relpath(file_path, archive_folder)
                    zipf.write(file_path, os.path.join(archive_name, arcname))

        # Clean up the temporary folder
        shutil.rmtree(archive_folder)

        # Get file size
        size_mb = round(os.path.getsize(zip_filepath) / (1024 * 1024), 2)

        # Mark as completed
        set_archive_status(
            'completed',
            filename=zip_filename,
            size_mb=size_mb,
            message=f"Archive created successfully: {zip_filename} ({size_mb} MB)"
        )

        # Log the operation
        log_reviewer_operation(
            "create_site_archive", requesting_user,
            {"filename": zip_filename, "size_mb": size_mb},
            True
        )

    except Exception as e:
        # Clean up on failure
        if os.path.exists(archive_folder):
            shutil.rmtree(archive_folder)

        set_archive_status('error', error=str(e))

        log_reviewer_operation(
            "create_site_archive", requesting_user,
            {"error": str(e)},
            False
        )


def delete_archive(filename):
    """Delete an archive file.

    Returns:
        Tuple of (success: bool, message: str)
    """
    # Validate filename to prevent path traversal
    if not filename.startswith('crackmesone_') or not filename.endswith('.zip'):
        return False, "Invalid archive filename"

    if '/' in filename or '\\' in filename or '..' in filename:
        return False, "Invalid archive filename"

    filepath = os.path.join(ARCHIVE_DIR, filename)

    if not os.path.exists(filepath):
        return False, "Archive not found"

    try:
        os.remove(filepath)
        return True, f"Archive '{filename}' deleted successfully"
    except Exception as e:
        return False, f"Error deleting archive: {str(e)}"


@reviewer_bp.route('/sitearchive', methods=['GET', 'POST'])
@admin_required
def sitearchive(current_user):
    """Manage site archives (admin only)."""
    message = None
    error = None

    if request.method == 'POST':
        validate_csrf_token()
        action = request.form.get('action')

        if action == 'create':
            # Check if archive is already running
            status = get_archive_status()
            if status.get('status') == 'running':
                error = "An archive is already being created. Please wait."
            else:
                # Clear any old status and start background thread
                clear_archive_status()
                set_archive_status('running', step='Starting...')

                thread = threading.Thread(
                    target=create_site_archive_background,
                    args=(current_user['username'],)
                )
                thread.daemon = True
                thread.start()

                message = "Archive creation started. This page will update automatically."

        elif action == 'delete':
            filename = request.form.get('filename')
            success, msg = delete_archive(filename)
            if success:
                message = msg
                log_reviewer_operation(
                    "delete_site_archive", current_user['username'],
                    {"filename": filename},
                    True
                )
            else:
                error = msg
                log_reviewer_operation(
                    "delete_site_archive", current_user['username'],
                    {"filename": filename, "error": msg},
                    False
                )

        elif action == 'clear_status':
            # Allow clearing stuck status
            clear_archive_status()
            message = "Status cleared."

    archives = get_archive_list()
    status = get_archive_status()

    return render_template(
        'reviewer/sitearchive.html',
        user=current_user['username'],
        is_admin=current_user['is_admin'],
        archives=archives,
        message=message,
        error=error,
        archive_status=status
    )


@reviewer_bp.route('/sitearchive/status')
@admin_required
def sitearchive_status(current_user):
    """Get archive creation status (JSON endpoint for polling)."""
    status = get_archive_status()
    return jsonify(status)


@reviewer_bp.route('/downloadarchive/<filename>')
@admin_required
def downloadarchive(current_user, filename):
    """Download a site archive (admin only)."""
    # Validate filename to prevent path traversal
    if not filename.startswith('crackmesone_') or not filename.endswith('.zip'):
        abort(400)

    if '/' in filename or '\\' in filename or '..' in filename:
        abort(400)

    filepath = os.path.join(ARCHIVE_DIR, filename)

    if not os.path.exists(filepath):
        abort(404)

    log_reviewer_operation(
        "download_site_archive", current_user['username'],
        {"filename": filename},
        True
    )

    return send_file(filepath, as_attachment=True, download_name=filename)
