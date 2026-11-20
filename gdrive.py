"""Google Drive helper: sends HR's downloads (Excel lists and applicant documents) to a Drive folder.

It talks to the Drive REST API through a Google *service account* (a robot account). HR shares one
Drive folder with that account's email address, and the system creates its sub-folders and files inside.

The key is read from the environment variable GOOGLE_SERVICE_ACCOUNT_JSON (the whole JSON text), so it
never goes into GitHub. Only google-auth and requests are needed; there is no heavy Google client library.
"""
import json
import os
import re
import time

API = 'https://www.googleapis.com/drive/v3'
UPLOAD = 'https://www.googleapis.com/upload/drive/v3'
SCOPES = ['https://www.googleapis.com/auth/drive']
FOLDER_MIME = 'application/vnd.google-apps.folder'

_SESSION = None          # created on first use (tests put a fake session here)


class DriveError(Exception):
    """A problem HR can understand and act on. The message is safe to show on the page."""


# ------------------------------------------------------------------ setup
def _key_info():
    raw = os.environ.get('GOOGLE_SERVICE_ACCOUNT_JSON', '').strip()
    if not raw:
        return None
    try:
        info = json.loads(raw)
    except ValueError:
        return None
    return info if isinstance(info, dict) and info.get('client_email') and info.get('private_key') else None


def configured():
    """True when the service account key has been added to the server."""
    return _SESSION is not None or _key_info() is not None


def service_account_email():
    info = _key_info()
    return info['client_email'] if info else (getattr(_SESSION, 'email', '') if _SESSION is not None else '')


def _session():
    global _SESSION
    if _SESSION is None:
        info = _key_info()
        if not info:
            raise DriveError('Google Drive is not connected yet: the service account key is missing on the server.')
        from google.oauth2 import service_account
        from google.auth.transport.requests import AuthorizedSession
        creds = service_account.Credentials.from_service_account_info(info, scopes=SCOPES)
        _SESSION = AuthorizedSession(creds)
    return _SESSION


def _request(method, url, **kwargs):
    """One Drive call, retried a few times when Google says 'busy'."""
    last = None
    for attempt in range(3):
        try:
            resp = _session().request(method, url, timeout=25, **kwargs)
        except DriveError:
            raise
        except Exception as exc:                       # network trouble
            last = exc
            time.sleep(0.5 * (attempt + 1))
            continue
        if resp.status_code in (429, 500, 502, 503, 504):
            last = DriveError(f'Google Drive is busy (error {resp.status_code}).')
            time.sleep(0.6 * (attempt + 1))
            continue
        return resp
    raise DriveError('Could not reach Google Drive. Please try again in a moment.') from last


def _fail(resp, what):
    try:
        message = resp.json().get('error', {}).get('message', '')
    except Exception:
        message = ''
    raise DriveError(f'Google Drive refused to {what} (error {resp.status_code}). {message}'.strip())


# ------------------------------------------------------------------ helpers
def parse_folder_id(text):
    """Accepts a Drive folder link or a bare folder ID and returns the ID (or None)."""
    text = (text or '').strip()
    for pattern in (r'/folders/([A-Za-z0-9_-]{10,})', r'[?&]id=([A-Za-z0-9_-]{10,})'):
        m = re.search(pattern, text)
        if m:
            return m.group(1)
    return text if re.fullmatch(r'[A-Za-z0-9_-]{10,}', text) else None


def safe_name(text, default='Untitled', limit=100):
    """A file or folder name that Drive and Windows both accept."""
    name = re.sub(r'[\\/:*?"<>|\r\n\t]+', ' ', str(text or ''))
    name = re.sub(r'\s+', ' ', name).strip(' .')
    return (name[:limit].strip(' .')) or default


def safe_link(url):
    """Only ever show links that really point at Google."""
    url = str(url or '')
    return url if re.match(r'^https://(drive|docs)\.google\.com/', url) else ''


def _q(name):
    return name.replace('\\', '\\\\').replace("'", "\\'")


# ------------------------------------------------------------------ folders
def check_folder(folder_id):
    """Confirms the account can add files to this folder. Returns {'id', 'name', 'link'}."""
    resp = _request('GET', f'{API}/files/{folder_id}', params={
        'fields': 'id,name,mimeType,webViewLink,capabilities(canAddChildren)', 'supportsAllDrives': 'true'})
    if resp.status_code == 404:
        raise DriveError('That folder was not found, or it is not shared with the Google Drive account below. '
                         f'Share it with {service_account_email() or "the service account"} as Editor.')
    if resp.status_code != 200:
        _fail(resp, 'open that folder')
    data = resp.json()
    if data.get('mimeType') != FOLDER_MIME:
        raise DriveError('That link is not a folder. Open the folder in Google Drive and copy its link.')
    if not (data.get('capabilities') or {}).get('canAddChildren', False):
        raise DriveError('The Google Drive account can only view this folder. Share it as Editor.')
    return {'id': data['id'], 'name': data.get('name', ''), 'link': safe_link(data.get('webViewLink'))}


def _find(parent_id, name, folders_only=False):
    q = f"'{parent_id}' in parents and name = '{_q(name)}' and trashed = false"
    if folders_only:
        q += f" and mimeType = '{FOLDER_MIME}'"
    resp = _request('GET', f'{API}/files', params={
        'q': q, 'fields': 'files(id,name,webViewLink)', 'pageSize': 1,
        'supportsAllDrives': 'true', 'includeItemsFromAllDrives': 'true'})
    if resp.status_code != 200:
        _fail(resp, 'look inside the folder')
    files = resp.json().get('files', [])
    return files[0] if files else None


def ensure_folder(parent_id, name):
    """The ID of the sub-folder with this name, created if it does not exist yet."""
    name = safe_name(name, 'Folder')
    found = _find(parent_id, name, folders_only=True)
    if found:
        return found['id']
    resp = _request('POST', f'{API}/files', params={'supportsAllDrives': 'true', 'fields': 'id'},
                    json={'name': name, 'mimeType': FOLDER_MIME, 'parents': [parent_id]})
    if resp.status_code not in (200, 201):
        _fail(resp, 'create a folder')
    return resp.json()['id']


def list_child_names(parent_id):
    """Names of everything already inside a folder (lower-case), used to skip files saved earlier."""
    names, token = set(), None
    while True:
        params = {'q': f"'{parent_id}' in parents and trashed = false", 'fields': 'nextPageToken,files(name)',
                  'pageSize': 200, 'supportsAllDrives': 'true', 'includeItemsFromAllDrives': 'true'}
        if token:
            params['pageToken'] = token
        resp = _request('GET', f'{API}/files', params=params)
        if resp.status_code != 200:
            _fail(resp, 'list the folder')
        data = resp.json()
        names.update(f['name'].lower() for f in data.get('files', []))
        token = data.get('nextPageToken')
        if not token:
            return names


# ------------------------------------------------------------------ files
def upload_bytes(parent_id, name, data, mimetype='application/octet-stream'):
    """Saves a file inside a folder. Returns {'id', 'name', 'link'}."""
    name = safe_name(name, 'file')
    boundary = 'bulsu' + os.urandom(8).hex()
    meta = json.dumps({'name': name, 'parents': [parent_id]}).encode('utf-8')
    body = (f'--{boundary}\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n'.encode() + meta +
            f'\r\n--{boundary}\r\nContent-Type: {mimetype}\r\n\r\n'.encode() + data +
            f'\r\n--{boundary}--'.encode())
    resp = _request('POST', f'{UPLOAD}/files', params={
        'uploadType': 'multipart', 'supportsAllDrives': 'true', 'fields': 'id,name,webViewLink'},
        data=body, headers={'Content-Type': f'multipart/related; boundary={boundary}'})
    if resp.status_code not in (200, 201):
        _fail(resp, 'save the file')
    info = resp.json()
    return {'id': info['id'], 'name': info.get('name', name), 'link': safe_link(info.get('webViewLink'))}
