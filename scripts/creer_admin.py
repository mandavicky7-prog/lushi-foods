"""Cree (ou met a jour) un compte de l'espace admin Lushi Foods.

La methode recommandee reste la commande Flask :

    flask --app app create-admin

Ce script historique est conserve et ecrit desormais dans `users` (role admin).
Exemples :
    python scripts/creer_admin.py admin@exemple.com
    python scripts/creer_admin.py admin@exemple.com --password "motdepasse" --name "Lushi Foods"
    python scripts/creer_admin.py --list
"""
import argparse
import getpass
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from werkzeug.security import generate_password_hash  # noqa: E402

from app import app, get_db, init_db, now_iso  # noqa: E402


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description="Gere les comptes de l'espace admin.")
    parser.add_argument("email", nargs="?", help="E-mail du compte admin")
    parser.add_argument("--password", help="Mot de passe (demande en interactif si absent)")
    parser.add_argument("--name", default="Administrateur", help="Nom affiche")
    parser.add_argument("--list", action="store_true", help="Liste les comptes admin")
    return parser.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    with app.app_context():
        init_db()
        db = get_db()
        if args.list:
            rows = db.execute(
                "SELECT id, email, name, created_at FROM users "
                "WHERE role = 'admin' ORDER BY id"
            ).fetchall()
            if not rows:
                print("Aucun compte admin.")
                return 0
            for row in rows:
                print(f"#{row['id']} {row['email']} | {row['name'] or '-'} | {row['created_at']}")
            return 0

        email = (args.email or "").strip().lower()
        if not email or "@" not in email:
            print("E-mail admin valide obligatoire.")
            return 2
        password = args.password
        if password is None:
            if not sys.stdin.isatty():
                print("Indiquez --password (ou lancez le script dans un terminal).")
                return 2
            password = getpass.getpass("Mot de passe admin : ")
            confirm = getpass.getpass("Confirmez le mot de passe : ")
            if password != confirm:
                print("Les mots de passe ne correspondent pas.")
                return 2
        if len(password) < 8:
            print("Mot de passe : 8 caracteres minimum.")
            return 2

        existing = db.execute(
            "SELECT * FROM users WHERE lower(email) = ?", (email,)
        ).fetchone()
        if existing and existing["role"] != "admin":
            print("Cet email appartient deja a un compte proprietaire ou client.")
            return 2
        if existing:
            db.execute(
                "UPDATE users SET password_hash = ?, name = ? WHERE id = ?",
                (generate_password_hash(password), args.name or existing["name"], existing["id"]),
            )
            print(f"Compte admin mis a jour : {email}")
        else:
            db.execute(
                "INSERT INTO users (email, password_hash, role, name, created_at) "
                "VALUES (?, ?, 'admin', ?, ?)",
                (email, generate_password_hash(password), args.name or None, now_iso()),
            )
            print(f"Compte admin cree : {email}")
        db.commit()
    return 0


if __name__ == "__main__":
    sys.exit(main())
