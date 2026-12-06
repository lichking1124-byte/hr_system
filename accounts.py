"""Admin account management (HRMO only) + own-password change + audit log viewer."""
import re
import secrets

from flask import Blueprint, render_template, request, redirect, url_for, flash, session

import database
from auth import (ROLES, ROLE_HRMO, ROLE_FULLTIME, ROLE_PARTTIME, ROLE_FULLTIME_MEMBER,
                  ROLE_PARTTIME_MEMBER, employment_status_for_role, log_action, utcnow)
from passwords import hash_password, verify_password, password_problem

accounts = Blueprint("accounts", __name__)

USERNAME_RE = re.compile(r"^[a-z0-9._-]{3,30}$")


def _role_scope_for(session_role):
    """Which roles the current session may create accounts for, or manage (toggle, reset
    password, delete, change role of) existing accounts of.
    - Super Admin: every role.
    - A team's Head: their own Head role AND their team's Member role — so a Head can create
      and manage Members (and, if there's ever more than one, fellow Heads) on their own team.
    - A team's Member: only that team's Member role — a Member can manage fellow Members, but
      can never see, touch, or tamper with the Head's account, the other team, or the Super
      Admin, even by guessing a user ID in the URL.
    Job/applicant/screening/Drive/Audit access is separate from this — see
    employment_status_for_role() in auth.py, which gives a Member the exact same team access as
    their Head. This function only governs ACCOUNT management."""
    if session_role == ROLE_HRMO:
        return set(ROLES.keys())
    if session_role == ROLE_FULLTIME:
        return {ROLE_FULLTIME, ROLE_FULLTIME_MEMBER}
    if session_role == ROLE_PARTTIME:
        return {ROLE_PARTTIME, ROLE_PARTTIME_MEMBER}
    if session_role == ROLE_FULLTIME_MEMBER:
        return {ROLE_FULLTIME_MEMBER}
    if session_role == ROLE_PARTTIME_MEMBER:
        return {ROLE_PARTTIME_MEMBER}
    return set()


def _active_hrmo_count(conn, excluding_id=None):
    q = "SELECT COUNT(*) AS n FROM admin_users WHERE role = 'hrmo' AND is_active = 1"
    params = ()
    if excluding_id is not None:
        q += " AND id <> ?"
        params = (excluding_id,)
    return conn.execute(q, params).fetchone()["n"]


def _temp_password():
    # letters + digits so it always satisfies the password policy
    return secrets.token_urlsafe(6).replace("-", "a").replace("_", "7") + "9x"


@accounts.route("/admin/users", methods=["GET", "POST"])
def users():
    conn = database.get_db()
    my_role = session.get("role")
    allowed_roles = _role_scope_for(my_role)

    if request.method == "POST":
        username = request.form.get("username", "").strip().lower()
        full_name = request.form.get("full_name", "").strip()
        role = request.form.get("role", "")
        if not USERNAME_RE.match(username):
            flash("Username must be 3–30 characters: lowercase letters, numbers, dot, dash or underscore.")
        elif not full_name:
            flash("Full name is required.")
        elif role not in allowed_roles:
            flash("Please choose a valid role.")
        elif conn.execute("SELECT id FROM admin_users WHERE username = ?", (username,)).fetchone():
            flash("That username is already taken.")
        else:
            temp = _temp_password()
            conn.execute(
                "INSERT INTO admin_users (username, password, role, full_name, is_active, must_change_password) "
                "VALUES (?, ?, ?, ?, 1, 1)",
                (username, hash_password(temp), role, full_name),
            )
            conn.commit()
            log_action("user.create", "user", username, f"role={role}")
            flash(f"Account created for {username}. Temporary password (shown once): {temp}")
        conn.close()
        return redirect(url_for("accounts.users"))

    if my_role == ROLE_HRMO:
        rows = conn.execute(
            "SELECT id, username, full_name, role, is_active, last_login, created_at FROM admin_users ORDER BY username"
        ).fetchall()
    else:
        # A Recruitment Head only ever sees accounts on their own team — not the other team's,
        # and not the Super Admin's.
        placeholders = ",".join("?" * len(allowed_roles))
        rows = conn.execute(
            f"SELECT id, username, full_name, role, is_active, last_login, created_at FROM admin_users "
            f"WHERE role IN ({placeholders}) ORDER BY username",
            tuple(allowed_roles),
        ).fetchall()
    conn.close()
    return render_template("admin/users.html", users=rows, allowed_roles=allowed_roles,
                           can_change_role=(my_role == ROLE_HRMO))


@accounts.route("/admin/users/<int:user_id>/toggle", methods=["POST"])
def toggle_user(user_id):
    conn = database.get_db()
    u = conn.execute("SELECT * FROM admin_users WHERE id = ?", (user_id,)).fetchone()
    if not u:
        conn.close()
        return "User not found", 404
    if u["role"] not in _role_scope_for(session.get("role")):
        conn.close()
        flash("You can only manage accounts on your own team.")
        return redirect(url_for("accounts.users"))
    if u["id"] == session.get("user_id"):
        flash("You cannot deactivate your own account.")
    elif u["is_active"] and u["role"] == ROLE_HRMO and _active_hrmo_count(conn, excluding_id=u["id"]) == 0:
        flash("At least one active HRMO Administrator is required.")
    else:
        new_state = 0 if u["is_active"] else 1
        conn.execute("UPDATE admin_users SET is_active = ? WHERE id = ?", (new_state, user_id))
        conn.commit()
        log_action("user.activate" if new_state else "user.deactivate", "user", u["username"])
        flash(f"{u['username']} has been {'activated' if new_state else 'deactivated'}.")
    conn.close()
    return redirect(url_for("accounts.users"))


@accounts.route("/admin/users/<int:user_id>/delete", methods=["POST"])
def delete_user(user_id):
    """Permanently removes an account. Unlike deactivating, this cannot be undone — there is
    no restore. Scoped the same way as every other account action: the Super Admin can delete
    any account, a Recruitment Head only one on their own team, and nobody can delete
    themselves or the last active HRMO Administrator."""
    conn = database.get_db()
    u = conn.execute("SELECT * FROM admin_users WHERE id = ?", (user_id,)).fetchone()
    if not u:
        conn.close()
        return "User not found", 404
    if u["role"] not in _role_scope_for(session.get("role")):
        conn.close()
        flash("You can only manage accounts on your own team.")
        return redirect(url_for("accounts.users"))
    if u["id"] == session.get("user_id"):
        flash("You cannot delete your own account.")
    elif u["is_active"] and u["role"] == ROLE_HRMO and _active_hrmo_count(conn, excluding_id=u["id"]) == 0:
        flash("At least one active HRMO Administrator is required.")
    else:
        username = u["username"]
        conn.execute("DELETE FROM admin_users WHERE id = ?", (user_id,))
        conn.commit()
        log_action("user.delete", "user", username, f"role={u['role']}")
        flash(f"{username}'s account was permanently deleted.")
    conn.close()
    return redirect(url_for("accounts.users"))


@accounts.route("/admin/users/<int:user_id>/role", methods=["POST"])
def set_role(user_id):
    role = request.form.get("role", "")
    conn = database.get_db()
    u = conn.execute("SELECT * FROM admin_users WHERE id = ?", (user_id,)).fetchone()
    scope = _role_scope_for(session.get("role"))
    if not u or role not in ROLES:
        conn.close()
        flash("Invalid request.")
        return redirect(url_for("accounts.users"))
    if u["role"] not in scope or role not in scope:
        conn.close()
        flash("You can only manage accounts on your own team.")
        return redirect(url_for("accounts.users"))
    if u["id"] == session.get("user_id"):
        flash("You cannot change your own role.")
    elif u["role"] == ROLE_HRMO and role != ROLE_HRMO and _active_hrmo_count(conn, excluding_id=u["id"]) == 0:
        flash("At least one active HRMO Administrator is required.")
    else:
        conn.execute("UPDATE admin_users SET role = ? WHERE id = ?", (role, user_id))
        conn.commit()
        log_action("user.role_change", "user", u["username"], f"{u['role']} -> {role}")
        flash(f"{u['username']} is now {ROLES[role]}.")
    conn.close()
    return redirect(url_for("accounts.users"))


@accounts.route("/admin/users/<int:user_id>/reset-password", methods=["POST"])
def reset_password(user_id):
    conn = database.get_db()
    u = conn.execute("SELECT * FROM admin_users WHERE id = ?", (user_id,)).fetchone()
    if not u:
        conn.close()
        return "User not found", 404
    if u["role"] not in _role_scope_for(session.get("role")):
        conn.close()
        flash("You can only manage accounts on your own team.")
        return redirect(url_for("accounts.users"))
    temp = _temp_password()
    conn.execute(
        "UPDATE admin_users SET password = ?, must_change_password = 1, password_changed_at = ? WHERE id = ?",
        (hash_password(temp), utcnow(), user_id),
    )
    conn.commit()
    conn.close()
    log_action("user.password_reset", "user", u["username"])
    flash(f"Temporary password for {u['username']} (shown once): {temp}")
    return redirect(url_for("accounts.users"))


@accounts.route("/admin/account", methods=["GET", "POST"])
def account():
    conn = database.get_db()
    user = conn.execute("SELECT * FROM admin_users WHERE id = ?", (session.get("user_id"),)).fetchone()
    if request.method == "POST":
        current = request.form.get("current_password", "")
        new = request.form.get("new_password", "")
        confirm = request.form.get("confirm_password", "")
        problem = password_problem(new, user["username"])
        if not verify_password(current, user["password"]):
            flash("Your current password is incorrect.")
            log_action("auth.password_change_failed")
        elif new != confirm:
            flash("The new passwords do not match.")
        elif problem:
            flash(problem)
        else:
            conn.execute(
                "UPDATE admin_users SET password = ?, must_change_password = 0, password_changed_at = ? WHERE id = ?",
                (hash_password(new), utcnow(), user["id"]),
            )
            conn.commit()
            conn.close()
            log_action("auth.password_changed")
            flash("Password updated.")
            return redirect(url_for("admin_home"))
    conn.close()
    return render_template("admin/account.html", user=user)


@accounts.route("/admin/audit")
def audit():
    """The Super Admin sees every entry. A Recruitment Head sees only entries about their own
    team: jobs and applicants of their own employment type, account actions on their own
    team's users, and anything they personally did (so their own logins etc. always show)."""
    q = request.args.get("q", "").strip().lower()
    my_role = session.get("role")
    my_type = employment_status_for_role(my_role)

    # Resolves a 'job' target to its own employment_status, an 'applicant' target to its job's
    # employment_status, and a 'user' target to that account's role — so one team-scope check
    # covers job postings, applicants, and account-management entries alike.
    joins = (
        " FROM audit_log a"
        " LEFT JOIN job_postings jp ON a.target_type = 'job' AND CAST(jp.id AS TEXT) = a.target_id"
        " LEFT JOIN applicants ap ON a.target_type = 'applicant' AND CAST(ap.id AS TEXT) = a.target_id"
        " LEFT JOIN job_postings jp2 ON ap.job_id = jp2.id"
        " LEFT JOIN admin_users u ON a.target_type = 'user' AND u.username = a.target_id"
    )
    where_parts, params = [], []
    if my_type is not None:
        where_parts.append(
            "(LOWER(COALESCE(a.username,'')) = LOWER(?) OR jp.employment_status = ? "
            "OR jp2.employment_status = ? OR u.role = ?)"
        )
        params += [session.get("admin", ""), my_type, my_type, my_role]
    if q:
        like = f"%{q}%"
        where_parts.append(
            "(LOWER(COALESCE(a.username,'')) LIKE ? OR LOWER(a.action) LIKE ? "
            "OR LOWER(COALESCE(a.details,'')) LIKE ? OR LOWER(COALESCE(a.target_id,'')) LIKE ?)"
        )
        params += [like, like, like, like]
    where_sql = (" WHERE " + " AND ".join(where_parts)) if where_parts else ""

    conn = database.get_db()
    rows = conn.execute(f"SELECT a.* {joins}{where_sql} ORDER BY a.id DESC LIMIT 300", tuple(params)).fetchall()
    conn.close()
    return render_template("admin/audit.html", rows=rows, q=q)
