/* Saves HR's downloads into a Google Drive folder, from HR's own browser.
 *
 * HR signs in to Google in a pop-up (Google Identity Services). The page then uploads straight to Drive with that
 * sign-in. The website server never sees a Google password or key; it only remembers which folder to use.
 */
(function (global) {
    'use strict';

    var SCOPE = 'https://www.googleapis.com/auth/drive';
    var API = 'https://www.googleapis.com/drive/v3';
    var UPLOAD = 'https://www.googleapis.com/upload/drive/v3';
    var FOLDER = 'application/vnd.google-apps.folder';

    var cfg = { clientId: '', folderId: '' };
    var tokenState = { token: null, expires: 0 };
    var gisPromise = null;
    var folderCache = {};

    function DriveError(message, fatal) {
        var e = new Error(message);
        e.name = 'DriveError';
        e.fatal = !!fatal;               // fatal: stop the whole run (sign-in, folder or storage problems)
        return e;
    }

    function configure(c) {
        cfg.clientId = (c && c.clientId) || '';
        cfg.folderId = (c && c.folderId) || '';
    }

    function delay(ms) { return new Promise(function (resolve) { setTimeout(resolve, ms); }); }

    /* ------------------------------------------------------------ Google sign-in */
    function gisReady() {
        return !!(global.google && global.google.accounts && global.google.accounts.oauth2);
    }

    function loadGis() {
        if (gisReady()) { return Promise.resolve(); }
        if (gisPromise) { return gisPromise; }
        gisPromise = new Promise(function (resolve, reject) {
            var s = document.createElement('script');
            s.src = 'https://accounts.google.com/gsi/client';
            s.async = true;
            s.onload = function () { resolve(); };
            s.onerror = function () {
                gisPromise = null;
                reject(DriveError('Could not load Google sign-in. Check the internet connection and try again.', true));
            };
            document.head.appendChild(s);
        });
        return gisPromise;
    }

    /* Loads Google's sign-in script early, so the pop-up opens straight from the click (browsers block late pop-ups). */
    function preload() { loadGis().catch(function () {}); }

    function requestToken() {
        return new Promise(function (resolve, reject) {
            var client = global.google.accounts.oauth2.initTokenClient({
                client_id: cfg.clientId,
                scope: SCOPE,
                callback: function (resp) {
                    if (!resp || resp.error || !resp.access_token) {
                        reject(DriveError('Google sign-in was not completed. Please try again.', true));
                        return;
                    }
                    tokenState.token = resp.access_token;
                    tokenState.expires = Date.now() + (Number(resp.expires_in) || 3600) * 1000;
                    resolve(tokenState.token);
                },
                error_callback: function (err) {
                    var closed = err && err.type === 'popup_closed';
                    reject(DriveError(closed ? 'The Google sign-in window was closed before it finished.'
                        : 'The Google sign-in pop-up was blocked. Allow pop-ups for this site and try again.', true));
                }
            });
            client.requestAccessToken();
        });
    }

    function getToken() {
        if (tokenState.token && Date.now() < tokenState.expires - 60000) { return Promise.resolve(tokenState.token); }
        if (!cfg.clientId) {
            return Promise.reject(DriveError('Google sign-in has not been set up on the website yet.', true));
        }
        return gisReady() ? requestToken() : loadGis().then(requestToken);
    }

    /* ------------------------------------------------------------ Drive calls */
    function failure(resp, what) {
        return resp.json().catch(function () { return {}; }).then(function (j) {
            var m = (j.error && j.error.message) || '';
            var fatal = false;
            if (resp.status === 403 && /quota|storage/i.test(m)) {
                m = 'The Google account is out of storage space.'; fatal = true;
            } else if (resp.status === 403 || resp.status === 404) {
                m = 'Your Google account cannot use that folder. Sign in with the account that owns it, or one it is shared with as Editor.';
                fatal = true;
            }
            return DriveError('Google Drive refused to ' + what + ' (error ' + resp.status + '). ' + m, fatal);
        });
    }

    function drive(method, url, options) {
        options = options || {};
        var attempt = 0;
        function once() {
            return getToken().then(function (token) {
                var headers = { Authorization: 'Bearer ' + token };
                if (options.headers) { Object.keys(options.headers).forEach(function (k) { headers[k] = options.headers[k]; }); }
                return fetch(url, { method: method, headers: headers, body: options.body });
            }).then(function (resp) {
                if (resp.status === 401) {
                    tokenState.token = null;
                    throw DriveError('Your Google sign-in expired. Click the button again to sign in.', true);
                }
                if ((resp.status === 429 || resp.status >= 500) && attempt < 3) {
                    attempt += 1;
                    return delay(600 * attempt).then(once);
                }
                return resp;
            }, function (err) {
                if (err && err.name === 'DriveError') { throw err; }
                if (attempt < 3) { attempt += 1; return delay(600 * attempt).then(once); }
                throw DriveError('Could not reach Google Drive. Check the internet connection.', true);
            });
        }
        return once();
    }

    function esc(name) { return String(name).replace(/\\/g, '\\\\').replace(/'/g, "\\'"); }

    function parseFolderId(text) {
        text = String(text || '').trim();
        var m = text.match(/\/folders\/([A-Za-z0-9_-]{10,})/) || text.match(/[?&]id=([A-Za-z0-9_-]{10,})/);
        if (m) { return m[1]; }
        return /^[A-Za-z0-9_-]{10,}$/.test(text) ? text : null;
    }

    async function checkFolder(id) {
        var resp = await drive('GET', API + '/files/' + encodeURIComponent(id) + '?supportsAllDrives=true&fields=' +
            encodeURIComponent('id,name,mimeType,webViewLink,capabilities(canAddChildren)'));
        if (resp.status === 404) {
            throw DriveError('That folder was not found, or the Google account you signed in with cannot open it. Sign in with ' +
                'the account that owns the folder, or one it is shared with.', true);
        }
        if (!resp.ok) { throw await failure(resp, 'open that folder'); }
        var f = await resp.json();
        if (f.mimeType !== FOLDER) { throw DriveError('That link is not a folder. Open the folder in Google Drive and copy its link.', true); }
        if (!(f.capabilities && f.capabilities.canAddChildren)) {
            throw DriveError('You can only view this folder. Ask the owner to give your Google account Editor access.', true);
        }
        return { id: f.id, name: f.name, link: f.webViewLink };
    }

    async function ensureFolder(parentId, name) {
        var key = parentId + '/' + name;
        if (folderCache[key]) { return folderCache[key]; }
        var q = "'" + parentId + "' in parents and name = '" + esc(name) + "' and trashed = false and mimeType = '" + FOLDER + "'";
        var resp = await drive('GET', API + '/files?pageSize=1&supportsAllDrives=true&includeItemsFromAllDrives=true&fields=' +
            encodeURIComponent('files(id,name)') + '&q=' + encodeURIComponent(q));
        if (!resp.ok) { throw await failure(resp, 'look inside the folder'); }
        var found = (await resp.json()).files || [];
        var id;
        if (found.length) {
            id = found[0].id;
        } else {
            resp = await drive('POST', API + '/files?supportsAllDrives=true&fields=id', {
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ name: name, mimeType: FOLDER, parents: [parentId] })
            });
            if (!resp.ok) { throw await failure(resp, 'create a folder'); }
            id = (await resp.json()).id;
        }
        folderCache[key] = id;
        return id;
    }

    async function listNames(parentId) {
        var names = {};
        var token = '';
        do {
            var q = "'" + parentId + "' in parents and trashed = false";
            var url = API + '/files?pageSize=200&supportsAllDrives=true&includeItemsFromAllDrives=true&fields=' +
                encodeURIComponent('nextPageToken,files(name)') + '&q=' + encodeURIComponent(q) +
                (token ? '&pageToken=' + encodeURIComponent(token) : '');
            var resp = await drive('GET', url);
            if (!resp.ok) { throw await failure(resp, 'list the folder'); }
            var data = await resp.json();
            (data.files || []).forEach(function (f) { names[String(f.name).toLowerCase()] = true; });
            token = data.nextPageToken || '';
        } while (token);
        return names;
    }

    async function uploadBlob(parentId, name, blob, mime) {
        var boundary = 'bulsu' + Math.random().toString(16).slice(2);
        var body = new Blob([
            '--' + boundary + '\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n',
            JSON.stringify({ name: name, parents: [parentId] }),
            '\r\n--' + boundary + '\r\nContent-Type: ' + (mime || 'application/octet-stream') + '\r\n\r\n',
            blob,
            '\r\n--' + boundary + '--'
        ]);
        var resp = await drive('POST', UPLOAD + '/files?uploadType=multipart&supportsAllDrives=true&fields=' +
            encodeURIComponent('id,name,webViewLink'), {
            headers: { 'Content-Type': 'multipart/related; boundary=' + boundary },
            body: body
        });
        if (!resp.ok) { throw await failure(resp, 'save the file'); }
        return resp.json();
    }

    /* ------------------------------------------------------------ what HR clicks */
    function stamp() {
        var d = new Date(Date.now() + 8 * 3600 * 1000);                 // Philippine time
        return d.toISOString().slice(0, 16).replace('T', '_').replace(':', '');
    }

    function folderLink(id) { return 'https://drive.google.com/drive/folders/' + id; }

    function requireFolder() {
        if (!cfg.folderId) { throw DriveError('No Google Drive folder has been chosen yet.', true); }
    }

    async function saveExcel(o) {
        requireFolder();
        var status = o.onStatus || function () {};
        status('Signing in to Google…');
        var parts = await Promise.all([
            getToken(),
            fetch(o.url, { credentials: 'same-origin' }).then(function (r) {
                if (!r.ok) { throw DriveError('The website could not prepare the file (error ' + r.status + ').', true); }
                return r.blob();
            })
        ]);
        var blob = parts[1];
        if (!/spreadsheet|excel|octet-stream/i.test(blob.type || '')) {
            throw DriveError('The website did not return an Excel file. Please log in again and retry.', true);
        }
        status('Saving to Google Drive…');
        var parent = cfg.folderId;
        if (o.positionFolder) { parent = await ensureFolder(parent, o.positionFolder); }
        var dot = o.filename.lastIndexOf('.');
        var name = (dot > 0 ? o.filename.slice(0, dot) : o.filename) + '_' + stamp() + (dot > 0 ? o.filename.slice(dot) : '');
        var file = await uploadBlob(parent, name, blob,
            'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet');
        return { what: 'excel', name: file.name || name, link: file.webViewLink || folderLink(parent), folderLink: folderLink(parent) };
    }

    async function saveDocuments(o) {
        requireFolder();
        var status = o.onStatus || function () {};
        var progress = o.onProgress || function () {};
        var cancelled = o.isCancelled || function () { return false; };
        status('Signing in to Google…');
        var parts = await Promise.all([getToken(), fetch(o.manifestUrl, { credentials: 'same-origin' })]);
        if (!parts[1].ok) { throw DriveError('The website could not list the documents (error ' + parts[1].status + ').', true); }
        var manifest = await parts[1].json();
        if (!manifest.ok) { throw DriveError(manifest.error || 'The website could not list the documents.', true); }

        var total = 0;
        manifest.applicants.forEach(function (a) { total += a.docs.length; });
        var counts = { saved: 0, skipped: 0, failed: 0, total: total, stopped: false };
        if (!total) { return { what: 'documents', counts: counts, folderLink: '' }; }

        status('Opening the position folder…');
        var positionId = await ensureFolder(cfg.folderId, manifest.positionFolder);
        var done = 0;
        progress(0, total);
        for (var i = 0; i < manifest.applicants.length; i++) {
            var ap = manifest.applicants[i];
            if (cancelled()) { counts.stopped = true; break; }
            var folderId = await ensureFolder(positionId, ap.folder);
            var existing = await listNames(folderId);
            for (var j = 0; j < ap.docs.length; j++) {
                if (cancelled()) { counts.stopped = true; break; }
                var d = ap.docs[j];
                status('Saving ' + d.name + '…');
                if (existing[d.name.toLowerCase()]) {
                    counts.skipped += 1;
                } else {
                    try {
                        var r = await fetch(d.url, { credentials: 'same-origin' });
                        if (!r.ok) { throw new Error('file unavailable'); }
                        var blob = await r.blob();
                        await uploadBlob(folderId, d.name, blob, d.mime);
                        counts.saved += 1;
                        existing[d.name.toLowerCase()] = true;
                    } catch (err) {
                        if (err && err.name === 'DriveError' && err.fatal) { throw err; }
                        counts.failed += 1;
                    }
                }
                done += 1;
                progress(done, total);
            }
            if (counts.stopped) { break; }
        }
        return { what: 'documents', counts: counts, folderLink: folderLink(positionId) };
    }

    global.DriveSave = {
        configure: configure, preload: preload, parseFolderId: parseFolderId, checkFolder: checkFolder,
        saveExcel: saveExcel, saveDocuments: saveDocuments, getToken: getToken
    };
})(window);
