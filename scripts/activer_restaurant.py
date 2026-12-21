"""Active (ou desactive) l'abonnement d'un restaurant cote Lushi Foods.

Aucun paiement en ligne : apres avoir recu directement le reglement du
proprietaire (15 USD / mois), l'administrateur Lushi Foods peut utiliser
l'espace admin (/admin) ou ce script pour activer le restaurant.
Chaque activation enregistre un paiement d'abonnement dans l'historique admin.

Exemples :
    python scripts/activer_restaurant.py --list
    python scripts/activer_restaurant.py 1
    python scripts/activer_restaurant.py 1 --mois 3
    python scripts/activer_restaurant.py 1 --date 2027-01-15
    python scripts/activer_restaurant.py 1 --desactiver
    python scripts/activer_restaurant.py --email owner@exemple.com --mois 1
"""
import argparse
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from app import (  # noqa: E402
    activate_subscription,
    app,
    deactivate_subscription,
    get_db,
    init_db,
)


def parse_args(argv=None):
    parser = argparse.ArgumentParser(
        description="Active un restaurant apres paiement direct de l'abonnement."
    )
    parser.add_argument("restaurant_id", nargs="?", type=int, help="Identifiant du restaurant")
    parser.add_argument("--email", help="E-mail du proprietaire (tous ses restaurants)")
    parser.add_argument(
        "--mois", type=int, default=1, help="Duree de l'abonnement en mois (defaut : 1)"
    )
    parser.add_argument(
        "--date", help="Echeance explicite YYYY-MM-DD (prioritaire sur --mois)"
    )
    parser.add_argument(
        "--desactiver", action="store_true", help="Desactive le restaurant au lieu de l'activer"
    )
    parser.add_argument("--list", action="store_true", help="Liste les restaurants et leur statut")
    return parser.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    with app.app_context():
        init_db()
        db = get_db()

        if args.list:
            rows = db.execute(
                """SELECT r.id, r.name, r.subscription_status,
                          r.subscription_current_period_end, u.email AS owner_email
                   FROM restaurants r LEFT JOIN users u ON u.id = r.owner_id
                   ORDER BY r.id"""
            ).fetchall()
            if not rows:
                print("Aucun restaurant.")
                return 0
            for row in rows:
                echeance = row["subscription_current_period_end"] or "-"
                print(
                    f"#{row['id']} {row['name']} | {row['subscription_status']} "
                    f"| echeance {echeance} | {row['owner_email'] or '-'}"
                )
            return 0

        if not args.restaurant_id and not args.email:
            print("Indiquez un identifiant de restaurant, --email, ou --list.")
            return 2
        if args.mois < 1 or args.mois > 36:
            print("--mois doit etre compris entre 1 et 36.")
            return 2

        if args.restaurant_id:
            rows = db.execute(
                "SELECT * FROM restaurants WHERE id = ?", (args.restaurant_id,)
            ).fetchall()
        else:
            rows = db.execute(
                """SELECT r.* FROM restaurants r JOIN users u ON u.id = r.owner_id
                   WHERE lower(u.email) = lower(?) ORDER BY r.id""",
                (args.email.strip(),),
            ).fetchall()
        if not rows:
            print("Restaurant introuvable.")
            return 1

        if args.desactiver:
            for row in rows:
                deactivate_subscription(db, row["id"])
                print(f"Restaurant #{row['id']} {row['name']} desactive.")
            db.commit()
            return 0

        for row in rows:
            echeance = activate_subscription(
                db, row["id"], months=args.mois, period_end=args.date
            )
            print(
                f"Restaurant #{row['id']} {row['name']} active jusqu'au {echeance[:10]}."
            )
        db.commit()
    return 0


if __name__ == "__main__":
    sys.exit(main())
