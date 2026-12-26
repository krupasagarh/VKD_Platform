"""Create a separate operator platform from LCO details.

    python create_operator.py --name "Network Name" --owner "Owner" --phone 98XXXXXXXX --providers gtpl
    python create_operator.py --name "Network Name" --owner "Owner" --phone 98XXXXXXXX --providers gtpl,railtel --logo logo.png --start
"""
from __future__ import annotations

import argparse
from pathlib import Path

from app.operator_instances import create_operator, start_operator


def main() -> None:
    parser = argparse.ArgumentParser(description="Create a separate operator platform")
    parser.add_argument("--name", required=True, help="Network name")
    parser.add_argument("--owner", required=True, help="Owner name")
    parser.add_argument("--phone", required=True, help="Owner phone number")
    parser.add_argument("--providers", required=True, help="Comma list: railtel,gtpl,hathway,iptv,ott")
    parser.add_argument(
        "--features",
        default="",
        help="Comma list of platform features. Leave blank to turn every feature on.",
    )
    parser.add_argument("--logo", default="", help="Optional logo image path")
    parser.add_argument("--place", default="", help="Optional town or area")
    parser.add_argument("--start", action="store_true", help="Start the new platform on localhost")
    args = parser.parse_args()

    logo_bytes = None
    if args.logo:
        logo_bytes = Path(args.logo).read_bytes()
    profile = create_operator(
        network_name=args.name,
        owner_name=args.owner,
        phone=args.phone,
        providers=[part.strip() for part in args.providers.split(",")],
        logo_bytes=logo_bytes,
        place=args.place,
        features=None if not args.features.strip() else [part.strip() for part in args.features.split(",")],
    )
    print(f"Created {profile['network_name']}")
    print(f"  Folder : operators/{profile['slug']}")
    print(f"  URL    : {profile['url']}")
    if profile.get("phone_url"):
        print(f"  Phone  : {profile['phone_url']}")
    print(f"  Login  : {profile['username']} / {profile['password']}")
    print("  Mode   : simulate, with no VK Digital portal logins")
    if args.start:
        from app.operator_instances import verify_operator_ready

        start_operator(profile["slug"])
        verify_operator_ready(profile["slug"])
        print(f"Started {profile['url']}")


if __name__ == "__main__":
    main()
