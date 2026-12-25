"""CLI entry point for job-agent."""

from __future__ import annotations

import getpass
from pathlib import Path

import click

from job_agent.config import load_settings
from job_agent.db.models import Platform
from job_agent.db.session import get_session, init_db, schema_needs_migration
from job_agent.utils.crypto import encrypt
from job_agent.utils.logging import setup_logging


@click.group()
@click.option("--config", "-c", default=None, help="Path to config YAML override.")
@click.option(
    "--log-level",
    default="INFO",
    type=click.Choice(["DEBUG", "INFO", "WARNING", "ERROR"]),
)
@click.pass_context
def cli(ctx: click.Context, config: str | None, log_level: str) -> None:
    """Job Agent - Autonomous job application agent."""
    setup_logging(log_level=log_level)
    ctx.ensure_object(dict)
    ctx.obj["settings"] = load_settings(config)


@cli.command("init-db")
@click.pass_context
def cmd_init_db(ctx: click.Context) -> None:
    """Initialize the database (create all tables)."""
    settings = ctx.obj["settings"]
    init_db(settings)
    click.echo(f"Database initialized at: {settings.db_path}")


@cli.command("add-credential")
@click.argument(
    "platform",
    type=click.Choice(
        ["linkedin", "indeed", "glassdoor", "ziprecruiter", "dice", "wellfound"]
    ),
)
@click.option("--username", "-u", prompt=True, help="Platform username/email.")
@click.pass_context
def cmd_add_credential(ctx: click.Context, platform: str, username: str) -> None:
    """Store encrypted credentials for a platform."""
    from job_agent.db.repository import CredentialRepository

    password = getpass.getpass("Password: ")
    encrypted = encrypt(password)

    settings = ctx.obj["settings"]
    init_db(settings)
    session = get_session(settings)
    try:
        repo = CredentialRepository(session)
        repo.upsert(
            platform=Platform(platform),
            username=username,
            encrypted_password=encrypted,
        )
        session.commit()
        click.echo(f"Credentials stored for {platform}.")
    finally:
        session.close()


@cli.command("run")
@click.option("--profile", "-p", required=True, help="Path to profile YAML.")
@click.option(
    "--platform",
    type=click.Choice([p.value for p in Platform]),
)
@click.option("--dry-run", is_flag=True, help="Discover and match only, don't apply.")
@click.option(
    "--discover-only",
    is_flag=True,
    help="Discover and score jobs only; skip auto-apply and the approved queue.",
)
@click.option("--once", is_flag=True, help="Run once instead of on schedule.")
@click.pass_context
def cmd_run(
    ctx: click.Context,
    profile: str,
    platform: str | None,
    dry_run: bool,
    discover_only: bool,
    once: bool,
) -> None:
    """Run the job agent pipeline."""
    from job_agent.orchestrator.engine import OrchestratorEngine

    settings = ctx.obj["settings"]
    if dry_run:
        settings.agent.dry_run = True

    init_db(settings)
    engine = OrchestratorEngine(settings)
    if once:
        from job_agent.orchestrator.pipeline import run_outcome

        stats = engine.run_once(
            profile_path=profile,
            platform=platform,
            skip_activity_check=True,
            discover_only=discover_only,
        )
        outcome, message = run_outcome(stats) if isinstance(stats, dict) else ("", "")
        if outcome == "failed":
            # Scripts and cron must see the same failure the run stored.
            raise click.ClickException(message)
    else:
        engine.start(
            profile_path=profile, platform=platform, discover_only=discover_only
        )


@cli.command("notify-test")
@click.pass_context
def cmd_notify_test(ctx: click.Context) -> None:
    """Send one clearly-labelled test message to each enabled channel."""
    from job_agent.notifications import send_test_notifications

    settings = ctx.obj["settings"]
    results = send_test_notifications(settings)
    if not results:
        click.echo("No notification channels are enabled (see notifications.* config).")
        return
    failed = False
    for channel, ok in results.items():
        if ok is None:
            status = "SKIPPED (enabled but not configured)"
            failed = True
        elif ok:
            status = "OK"
        else:
            status = "FAILED"
            failed = True
        click.echo(f"{channel}: {status}")
    if failed:
        ctx.exit(1)


@cli.command("apply-approved")
@click.option(
    "--profile",
    "-p",
    default=None,
    type=click.Path(exists=True, dir_okay=False),
    help="Profile YAML to apply as: only its own and unowned approved jobs, "
    "with its details for screening questions (default: every approved job, "
    "no profile details).",
)
@click.pass_context
def cmd_apply_approved(ctx: click.Context, profile: str | None) -> None:
    """Apply to all approved jobs from the review queue (skips discovery)."""
    from job_agent.orchestrator.pipeline import apply_approved

    settings = ctx.obj["settings"]
    init_db(settings)
    stats = apply_approved(settings, profile or "")
    click.echo(
        f"Done: {stats['applied']} applied, {stats['failed']} failed, {stats['skipped']} skipped"
    )
    for note in stats.get("notes") or []:
        click.echo(f"Warning: {note}")
    if stats.get("other_profiles"):
        n = stats["other_profiles"]
        click.echo(
            f"Note: {n} approved job{'s' if n != 1 else ''} belong to other "
            "profiles (not applied)"
        )


@cli.command("requeue-match-errors")
@click.option(
    "--apply",
    is_flag=True,
    help="Actually reset jobs (default is a dry run that only reports counts).",
)
@click.pass_context
def cmd_requeue_match_errors(ctx: click.Context, apply: bool) -> None:
    """Reset jobs skipped only because of an old AI match error so they get rescored."""
    from job_agent.orchestrator.pipeline_steps import requeue_match_errors

    settings = ctx.obj["settings"]
    if apply:
        init_db(settings)
    elif schema_needs_migration(settings):
        # A dry run must not create, migrate or backfill the database.
        raise click.ClickException(
            "Database schema needs migration; run with --apply first."
        )
    session = get_session(settings)
    try:
        stats = requeue_match_errors(session, apply=apply)
    finally:
        session.close()
    if apply:
        click.echo(f"Found {stats['found']}; reset {stats['requeued']} to DISCOVERED")
    else:
        click.echo(
            f"Dry run: found {stats['found']} job(s) to requeue. Re-run with --apply."
        )


@cli.command("migrate-profile-names")
@click.option(
    "--profiles-dir",
    type=click.Path(file_okay=False, exists=True),
    default=None,
    help="Directory of profile YAMLs (default: the dashboard's profiles dir).",
)
@click.option(
    "--dry-run", is_flag=True, help="Only print the mapping; change nothing in the DB."
)
@click.pass_context
def cmd_migrate_profile_names(
    ctx: click.Context, profiles_dir: str | None, dry_run: bool
) -> None:
    """Re-key stored jobs from YAML display names to profile file ids.

    A job's owner is the profile file stem (``williams`` for ``williams.yaml``).
    Older rows hold the YAML ``name``; each is rewritten only when that name
    belongs to exactly one profile file. Ambiguous or unknown names are left
    alone and reported. Idempotent.
    """
    from job_agent.dashboard.routes.actions import profiles_dir as default_dir
    from job_agent.db.profile_ids import migrate_profile_names, recorded_profile_dirs

    settings = ctx.obj["settings"]
    if dry_run:
        if schema_needs_migration(settings):
            raise click.ClickException(
                "Database schema needs migration; run without --dry-run first."
            )
    else:
        init_db(settings)
    directory = Path(profiles_dir) if profiles_dir else default_dir()
    session = get_session(settings)
    try:
        extra, missing = recorded_profile_dirs(session)
        extra.append(default_dir())  # the dashboard's directory is also visible
        report = migrate_profile_names(
            session, directory, apply=not dry_run, extra_dirs=extra
        )
    finally:
        session.close()
    verb = "Would map" if dry_run else "Mapped"
    for name, (target, n) in report["mapped"].items():
        click.echo(f"{verb} {n} job(s): {name!r} -> {target!r}")
    for name, (targets, n) in report["ambiguous"].items():
        click.echo(
            f"Ambiguous, left alone ({n} job(s)): {name!r} matches {', '.join(targets)}"
        )
    for name, n in report["unknown"].items():
        click.echo(f"Unknown, left alone ({n} job(s)): {name!r}")
    for path in missing:
        click.echo(
            f"Warning: a past run used {path!r}, which no longer exists; "
            "legacy names of that profile cannot be verified, so review "
            "the mapped names above"
        )
    for value, (pid, others, n) in report["collisions"].items():
        click.echo(
            f"Collision, left alone ({n} job(s)): {value!r} is the id of {pid} "
            f"and the legacy display name of {', '.join(others)}; "
            "resolve these rows by hand"
        )
    click.echo(f"{verb} {report['rows_mapped']} job(s) in total")


@cli.command("reapply-filters")
@click.option("--profile", "-p", required=True, help="Path to profile YAML.")
@click.option(
    "--dry-run", is_flag=True, help="Only print counts; change nothing in the DB."
)
@click.option(
    "--include-unassigned",
    is_flag=True,
    help="Also judge jobs with no owning profile (e.g. from `search`). "
    "Skipping is irreversible, so only use this when this profile should decide.",
)
@click.pass_context
def cmd_reapply_filters(
    ctx: click.Context, profile: str, dry_run: bool, include_unassigned: bool
) -> None:
    """Skip stored new jobs that fail the current region/seniority filters.

    Also repairs duplicated "X\\nX" title/company/location text. Filter
    reapplication excludes jobs you already acted on (queued/applied/skipped/
    saved); text repair covers every status. Idempotent.
    """
    from job_agent.config import load_profile, profile_id_from_path
    from job_agent.orchestrator.pipeline_steps import (
        reapply_filters,
        repair_duplicated_text,
    )

    settings = ctx.obj["settings"]
    if dry_run:
        # Dry run must not touch the DB at all: no create/migrate/backfill.
        if schema_needs_migration(settings):
            raise click.ClickException(
                "Database schema needs migration; run without --dry-run first."
            )
    else:
        init_db(settings)
    prof = load_profile(profile)
    session = get_session(settings)
    try:
        fixed = repair_duplicated_text(session, apply=not dry_run)
        stats = reapply_filters(
            session,
            prof,
            settings.discovery,
            profile_id=profile_id_from_path(profile),
            apply=not dry_run,
            include_unassigned=include_unassigned,
        )
    finally:
        session.close()
    prefix = "Dry run: would repair" if dry_run else "Repaired"
    click.echo(f"{prefix} {fixed['repaired']} job(s) with duplicated text")
    verb = "would skip" if dry_run else "skipped"
    click.echo(f"Checked {stats['checked']} new job(s); {verb} {stats['skipped']}")


@cli.command("search")
@click.option(
    "--platform",
    "-P",
    default="linkedin",
    type=click.Choice([p.value for p in Platform]),
)
@click.option("--query", "-q", required=True, help="Search query.")
@click.option("--location", "-l", default="", help="Location filter.")
@click.option("--limit", "-n", default=25, help="Max results.")
@click.pass_context
def cmd_search(
    ctx: click.Context,
    platform: str,
    query: str,
    location: str,
    limit: int,
) -> None:
    """Search for jobs on a platform (without applying)."""
    click.echo(f"Searching {platform} for: {query}")
    # Imports deferred to avoid circular / heavy imports at startup
    from job_agent.orchestrator.pipeline import discover_jobs

    settings = ctx.obj["settings"]
    init_db(settings)
    jobs = discover_jobs(
        settings=settings,
        platform_name=platform,
        query=query,
        location=location,
        limit=limit,
    )
    click.echo(f"Found {len(jobs)} jobs:")
    for j in jobs:
        click.echo(f"  [{j.platform.value}] {j.title} @ {j.company} - {j.url}")
    if not jobs and platform in _BOARD_SOURCES:
        cfg = getattr(settings.platforms, platform, None)
        if cfg is not None and not [c for c in cfg.companies if c.strip()]:
            # Board sources only read the company boards you list; with none
            # configured the empty result says nothing about the query.
            click.echo(
                f"Hint: no {platform} company boards are configured. Add board "
                f"slugs under platforms.{platform}.companies in "
                'config/default.yaml (e.g. companies: ["anthropic"]).'
            )


_BOARD_SOURCES = ("greenhouse", "lever", "ashby")


@cli.command("dashboard")
@click.pass_context
def cmd_dashboard(ctx: click.Context) -> None:
    """Start the web dashboard."""
    from job_agent.dashboard.app import create_app

    settings = ctx.obj["settings"]
    init_db(settings)
    app = create_app(settings)
    app.run(
        host=settings.dashboard.host,
        port=settings.dashboard.port,
        debug=settings.dashboard.debug,
    )


@cli.command("launch-browser")
@click.option("--port", default=9222, help="CDP debugging port.")
@click.pass_context
def cmd_launch_browser(ctx: click.Context, port: int) -> None:
    """Launch Chrome with remote debugging for CDP-based platforms (Indeed, Glassdoor).

    Log into Indeed/Glassdoor in the opened browser, then run job-agent
    commands in another terminal. The agent will connect to this browser
    instead of launching its own, bypassing Cloudflare bot detection.
    """
    import shutil
    import subprocess
    import sys

    settings = ctx.obj["settings"]
    profile_dir = Path(settings.browser.state_dir).expanduser() / "cdp_profile"
    profile_dir.mkdir(parents=True, exist_ok=True)

    chrome = shutil.which("google-chrome") or shutil.which("google-chrome-stable")
    if not chrome:
        click.echo("Chrome not found. Install Google Chrome first.", err=True)
        sys.exit(1)

    cmd = [
        chrome,
        f"--remote-debugging-port={port}",
        f"--user-data-dir={profile_dir}",
        "--no-first-run",
        "--no-default-browser-check",
        "https://www.indeed.com",
        "https://www.glassdoor.com",
        "https://www.dice.com",
        "https://wellfound.com",
    ]
    click.echo(f"Launching Chrome with CDP on port {port}...")
    click.echo("Log into each site, then run job-agent in another terminal.")
    click.echo(f"CDP URL: http://localhost:{port}")
    try:
        subprocess.run(cmd, check=True)
    except KeyboardInterrupt:
        click.echo("\nBrowser closed.")


@cli.group("bot")
@click.pass_context
def cmd_bot(ctx: click.Context) -> None:
    """Manage interactive bots (Telegram, Discord)."""
    pass


@cmd_bot.command("telegram")
@click.pass_context
def cmd_bot_telegram(ctx: click.Context) -> None:
    """Start the interactive Telegram bot (long-polling)."""
    from job_agent.bots.telegram_bot import TelegramBot

    settings = ctx.obj["settings"]
    init_db(settings)
    bot = TelegramBot(settings)
    click.echo("Starting Telegram bot... (Ctrl+C to stop)")
    bot.start()


@cmd_bot.command("setup")
@click.pass_context
def cmd_bot_setup(ctx: click.Context) -> None:
    """Interactive setup wizard for Telegram and Discord bots."""
    click.echo("=== Bot Setup ===\n")

    # --- Telegram ---
    click.echo("-- Telegram Bot --")
    click.echo("  1. Message @BotFather on Telegram and send /newbot")
    click.echo("  2. Follow the prompts to name your bot")
    click.echo("  3. Copy the bot token BotFather gives you\n")

    if click.confirm("Set up Telegram bot now?", default=True):
        token = click.prompt("  Bot token (from BotFather)")
        click.echo("\n  To get your chat ID:")
        click.echo("  1. Send /start to your new bot in Telegram")
        click.echo(f"  2. Visit: https://api.telegram.org/bot{token}/getUpdates")
        click.echo('  3. Look for "chat":{"id":XXXXXXX} in the response\n')
        chat_id = click.prompt("  Your chat ID")

        click.echo("\n  Add these to your .env file:")
        click.echo(f"    TELEGRAM_BOT_TOKEN={token}")
        click.echo(f"    TELEGRAM_CHAT_ID={chat_id}")

        env_path = Path(".env")
        if click.confirm("\n  Write to .env automatically?", default=True):
            lines = []
            if env_path.exists():
                existing = env_path.read_text()
                for line in existing.splitlines():
                    if not line.startswith(
                        ("TELEGRAM_BOT_TOKEN=", "TELEGRAM_CHAT_ID=")
                    ):
                        lines.append(line)
            lines.append(f"TELEGRAM_BOT_TOKEN={token}")
            lines.append(f"TELEGRAM_CHAT_ID={chat_id}")
            env_path.write_text("\n".join(lines) + "\n")
            click.echo("  Saved to .env\n")
        click.echo("  Start with: job-agent bot telegram\n")

    # --- Discord ---
    click.echo("-- Discord Bot --")
    click.echo("  1. Go to https://discord.com/developers/applications")
    click.echo("  2. Create a New Application")
    click.echo("  3. Go to Bot tab and copy the token")
    click.echo("  4. Copy Application ID and Public Key from General tab")
    click.echo(
        "  5. Invite bot: OAuth2 > URL Generator > scopes: bot, applications.commands\n"
    )

    if click.confirm("Set up Discord bot now?", default=False):
        bot_token = click.prompt("  Bot token")
        app_id = click.prompt("  Application ID")
        pub_key = click.prompt("  Public Key")

        click.echo("\n  Add these to your .env file:")
        click.echo(f"    DISCORD_BOT_TOKEN={bot_token}")
        click.echo(f"    DISCORD_APPLICATION_ID={app_id}")
        click.echo(f"    DISCORD_PUBLIC_KEY={pub_key}")

        env_path = Path(".env")
        if click.confirm("\n  Write to .env automatically?", default=True):
            lines = []
            if env_path.exists():
                existing = env_path.read_text()
                for line in existing.splitlines():
                    if not line.startswith(
                        (
                            "DISCORD_BOT_TOKEN=",
                            "DISCORD_APPLICATION_ID=",
                            "DISCORD_PUBLIC_KEY=",
                        )
                    ):
                        lines.append(line)
            lines.append(f"DISCORD_BOT_TOKEN={bot_token}")
            lines.append(f"DISCORD_APPLICATION_ID={app_id}")
            lines.append(f"DISCORD_PUBLIC_KEY={pub_key}")
            env_path.write_text("\n".join(lines) + "\n")
            click.echo("  Saved to .env\n")

        click.echo("  Next steps:")
        click.echo("    1. Set Interactions Endpoint URL in Discord Developer Portal")
        click.echo("       to: https://your-domain/discord/interactions")
        click.echo(
            "    2. Register commands: job-agent bot discord-register --guild-id YOUR_GUILD_ID"
        )
        click.echo("    3. Start the dashboard: job-agent dashboard\n")

    click.echo(
        "Done! Run 'job-agent bot telegram' or 'job-agent dashboard' to get started."
    )


@cmd_bot.command("discord-register")
@click.option(
    "--guild-id", default=None, help="Guild ID for instant command availability."
)
@click.pass_context
def cmd_bot_discord_register(ctx: click.Context, guild_id: str | None) -> None:
    """Register Discord slash commands."""
    from job_agent.bots.discord_interactions import DiscordInteractionHandler

    settings = ctx.obj["settings"]
    handler = DiscordInteractionHandler(settings)
    if handler.register_commands(guild_id=guild_id):
        scope = f"guild {guild_id}" if guild_id else "global (may take up to 1h)"
        click.echo(f"Discord commands registered ({scope}).")
    else:
        click.echo(
            "Failed to register Discord commands. Check bot_token and application_id."
        )


@cli.command("setup")
@click.pass_context
def cmd_setup(ctx: click.Context) -> None:
    """Interactive setup wizard for new users."""
    settings = ctx.obj["settings"]
    click.echo("=== Job Agent Setup Wizard ===\n")

    # Step 1: Init DB
    click.echo("Step 1: Initializing database...")
    init_db(settings)
    click.echo(f"  Database created at: {settings.db_path}\n")

    # Step 2: API key check
    click.echo("Step 2: Checking API key...")
    if settings.anthropic_api_key:
        click.echo("  Anthropic API key found in environment.\n")
    else:
        click.echo("  WARNING: ANTHROPIC_API_KEY not set in .env or environment.")
        click.echo("  Set it before running the agent.\n")

    # Step 3: Add credentials
    if click.confirm("Step 3: Would you like to add platform credentials now?"):
        for p in ["linkedin", "indeed", "glassdoor"]:
            if click.confirm(f"  Add {p} credentials?", default=(p == "linkedin")):
                username = click.prompt(f"    {p} username/email")
                password = getpass.getpass(f"    {p} password: ")
                encrypted = encrypt(password)
                session = get_session(settings)
                try:
                    from job_agent.db.repository import CredentialRepository

                    CredentialRepository(session).upsert(
                        Platform(p), username, encrypted
                    )
                    session.commit()
                    click.echo(f"    {p} credentials saved.\n")
                finally:
                    session.close()

    # Step 4: Bot setup
    if click.confirm("Step 4: Set up Telegram or Discord bot notifications?"):
        ctx.invoke(cmd_bot_setup)

    click.echo("\nSetup complete! Next steps:")
    click.echo(
        "  1. Create a profile: cp config/profiles/example.yaml config/profiles/myprofile.yaml"
    )
    click.echo("  2. Edit the profile with your preferences")
    click.echo("  3. Add your master resume to config/resumes/master.md")
    click.echo("  4. Run: job-agent run --profile config/profiles/myprofile.yaml")
    click.echo("  5. Or start the dashboard: job-agent dashboard")


if __name__ == "__main__":
    cli()
