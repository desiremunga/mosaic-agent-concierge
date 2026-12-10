#!/usr/bin/env python
"""Mint, list and revoke invitation codes for the Mosaic Agent Concierge.

Public registration is invitation-only, so somebody has to hand out the
codes. This is that tool. It talks to the MACHINE surface (the local API,
loopback only) rather than opening the database itself, so the running
service stays the single writer of the database.

The plain code is returned ONCE, at the moment it is minted. The service
stores only its hash, so a lost code cannot be recovered - mint another
one and revoke the lost one.

Usage:
    mint_invite.py                          mint a single-use code
    mint_invite.py --max-uses 0             mint an unlimited code
    mint_invite.py --max-uses 5             mint a code good for five sign-ups
    mint_invite.py --expires-days 30        mint a code that expires in 30 days
    mint_invite.py --label "Ama's team"     label the code so you know who has it
    mint_invite.py --list                   list the invitations (no codes)
    mint_invite.py --revoke <id>            revoke an invitation
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request

API_BASE = os.environ.get("AC_API_BASE", "http://127.0.0.1:8810").rstrip("/")


def call(path: str, method: str = "GET", body: dict | None = None):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    request = urllib.request.Request(API_BASE + path, method=method, data=data)
    if data is not None:
        request.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            raw = response.read().decode("utf-8", "replace")
            status = response.status
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace")
        status = exc.code
    except urllib.error.URLError as exc:
        print(f"Cannot reach the local API at {API_BASE}: {exc.reason}", file=sys.stderr)
        print("Is the service running? Check the scheduled task.", file=sys.stderr)
        sys.exit(2)
    try:
        return status, json.loads(raw)
    except ValueError:
        return status, raw


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--label", default="", help="who this code is for")
    parser.add_argument("--max-uses", type=int, default=1,
                        help="how many sign-ups it allows (0 = unlimited)")
    parser.add_argument("--expires-days", type=int, default=None,
                        help="days until it expires")
    parser.add_argument("--list", action="store_true", help="list invitations")
    parser.add_argument("--revoke", default="", metavar="ID",
                        help="revoke an invitation by id")
    args = parser.parse_args()

    if args.list:
        status, payload = call("/api/invites")
        if status != 200:
            print(f"Could not list invitations: {payload}", file=sys.stderr)
            return 1
        rows = (payload or {}).get("invites", [])
        if not rows:
            print("No invitations yet.")
            return 0
        print(f"{'id':<20} {'label':<22} {'uses':<10} {'expires':<26} state")
        for row in rows:
            state = "revoked" if row.get("revoked") else (
                "used up" if (row.get("max_uses") and
                              row.get("uses", 0) >= row.get("max_uses")) else "live")
            limit = row.get("max_uses") or "unlimited"
            print(f"{row.get('id',''):<20} {str(row.get('label') or '')[:20]:<22} "
                  f"{str(row.get('uses',0))+'/'+str(limit):<10} "
                  f"{str(row.get('expires_at') or 'never'):<26} {state}")
        return 0

    if args.revoke:
        status, payload = call("/api/invites/revoke", "POST", {"id": args.revoke})
        if status != 200:
            print(f"Could not revoke: {payload}", file=sys.stderr)
            return 1
        print(f"Revoked {args.revoke}.")
        return 0

    body: dict = {"label": args.label, "max_uses": max(0, args.max_uses)}
    if args.expires_days is not None:
        body["expires_in_days"] = args.expires_days
    status, payload = call("/api/invites", "POST", body)
    if status != 201 or not isinstance(payload, dict) or not payload.get("code"):
        print(f"Could not mint an invitation: {payload}", file=sys.stderr)
        return 1
    invite = payload.get("invite") or {}
    print("")
    print("  INVITATION CODE")
    print("  " + "-" * 46)
    print(f"  {payload['code']}")
    print("  " + "-" * 46)
    print(f"  id:        {invite.get('id', '')}")
    print(f"  label:     {invite.get('label') or '(none)'}")
    print(f"  uses:      {invite.get('max_uses') or 'unlimited'}")
    print(f"  expires:   {invite.get('expires_at') or 'never'}")
    print("")
    print("  This code is shown ONCE. Save it now - only its hash is stored.")
    print("")
    return 0


if __name__ == "__main__":
    sys.exit(main())
