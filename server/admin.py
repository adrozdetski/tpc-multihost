"""Server-side administration, working directly on the server's data.

Run it inside the container: docker compose exec planet-sync planet-admin --help
Access to the server is the credential, so no admin token is needed.
"""
import os
import sys
import time

import typer
from fastapi import HTTPException

from server.app import (create_invite, describe, list_players, recover_world, remove_world, revoke_player,
                        rollback_world, transaction, versions_dir)

app = typer.Typer(help="Planet Sync server administration", no_args_is_help=True, pretty_exceptions_show_locals=False)


def when(timestamp):
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(timestamp)) if timestamp else "never"


def world_row(conn, wanted):
    """A current world, by name (ignoring case) or ID."""
    for row in conn.execute("SELECT * FROM worlds WHERE removed IS NULL"):
        if wanted.strip().casefold() in (row["name"].casefold(), row["id"]):
            return row
    raise HTTPException(404, f"No world {wanted!r}. See 'planet-admin worlds'")


def lookup(wanted):
    """Read a world without keeping the database locked, e.g. while asking a question."""
    with transaction() as conn:
        return world_row(conn, wanted)


def invite_link(code):
    url = os.environ.get("PUBLIC_URL", "").rstrip("/")
    return f"{url}/join/{code}" if url else f"https://<your server>/join/{code}  (set PUBLIC_URL in .env to print the full address)"


@app.command()
def invite(player: str = typer.Option(None, help="Add a device for this existing player instead of a new player."),
           hours: int = typer.Option(24, help="How long the invite can be used.")):
    """Create a one-time invite. The new player runs: planet-sync join <link>"""
    with transaction() as conn:
        result = create_invite(conn, player, hours)
    who = f"another device for {result['player']}" if result["player"] else "a new player"
    typer.echo(f"Invite for {who}, usable once until {when(result['expires'])}:\n\n  planet-sync join {invite_link(result['code'])}\n")


@app.command()
def players():
    """List players and their devices."""
    with transaction() as conn:
        rows = list_players(conn)
    for row in rows:
        state = f"revoked {when(row['revoked'])}" if row["revoked"] else f"{row['devices']} device(s), last seen {when(row['last_seen'])}"
        typer.echo(f"  {row['name']:<24} {row['steam_id'] or 'no Steam ID':<18} {state}")
    if not rows:
        typer.echo("No players yet. Create an invite with: planet-admin invite")


@app.command()
def revoke(name: str, yes: bool = typer.Option(False, "--yes", help="Don't ask for confirmation.")):
    """Sign a player out on every device. 'planet-admin invite --player NAME' lets them back in."""
    if not yes:
        typer.confirm(f"Revoke all of {name}'s devices?", abort=True)
    with transaction() as conn:
        revoke_player(conn, name)
    typer.echo(f"Revoked {name}. A world they are hosting stays locked until they finish or you recover it.")


@app.command()
def worlds():
    """List worlds, including where their versions are stored."""
    with transaction() as conn:
        rows = [describe(row) for row in conn.execute("SELECT * FROM worlds WHERE removed IS NULL ORDER BY created, id")]
    for w in rows:
        state = f"hosted by {w['host']}" + (" (stale)" if w["stale"] else "") if w["host"] else "idle"
        typer.echo(f"  {w['name']:<24} v{w['version']:<4} saved {when(w['updated'])}  {state}  added by {w['created_by'] or '?'}  [{versions_dir(w['id'])}]")


@app.command()
def recover(world: str, force: bool = typer.Option(False, "--force", help="Unlock even if the host's heartbeat is live.")):
    """Unlock a world whose host crashed. Their unsynced progress is not recovered."""
    row = lookup(world)
    if not row["host"]:
        typer.echo(f"{row['name']} is not locked.")
        return
    typer.confirm(f"Unlock {row['name']!r}, held by {row['host']}? Check that their game is closed first", abort=True)
    with transaction() as conn:
        recover_world(conn, row["id"], force)
    typer.echo(f"Unlocked. If {row['host']} can, they should run 'planet-sync resume' before anyone else hosts.")


@app.command()
def remove(world: str):
    """Take a world off the list. Its versions stay on disk."""
    row = lookup(world)
    typer.confirm(f"Remove {row['name']!r} (v{row['version']}) for all players?", abort=True)
    with transaction() as conn:
        kept = remove_world(conn, row["id"])
    typer.echo(f"Removed. Its versions are kept in {kept} under the data directory.")


@app.command()
def rollback(world: str, to: int = typer.Option(..., help="Version to go back to.")):
    """Publish an older version again as the newest one."""
    row = lookup(world)
    typer.confirm(f"Make version {to} of {row['name']!r} (now v{row['version']}) the current one for all players?", abort=True)
    with transaction() as conn:
        # Refused if the world changed while the question was open.
        result = rollback_world(conn, row["id"], to, row["version"])
    typer.echo(f"{row['name']} is now at version {result['version']}, a copy of version {to}.")


def main():
    try:
        app()
    except HTTPException as exc:
        typer.echo(f"ERROR: {exc.detail}", err=True)
        sys.exit(1)


if __name__ == "__main__":
    main()
