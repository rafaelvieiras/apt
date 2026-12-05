"""Command line: ``python -m aptrepo <command>``."""

from __future__ import annotations

import argparse
import os
import sys
import tomllib
from pathlib import Path

from . import publish as publisher
from . import recipe, repo, storage, upstream
from . import site as sitebuild

ROOT = Path(__file__).resolve().parent.parent


def _config(path: str) -> repo.RepoConfig:
    with open(path, "rb") as fh:
        return repo.RepoConfig.from_toml(tomllib.load(fh))


def cmd_check(args: argparse.Namespace) -> int:
    """Validate recipes and the licence gate without touching the network."""
    from . import licenses

    failures = 0
    for r in recipe.load_recipes(Path(args.recipes)):
        try:
            licenses.check(r.license)
            print(f"ok  {r.name}  ({r.kind}, {', '.join(sorted(r.assets))}, {r.license})")
        except licenses.LicenseError as exc:
            failures += 1
            print(f"ERR {r.name}: {exc}")
    return 1 if failures else 0


def cmd_plan(args: argparse.Namespace) -> int:
    """Show what a publish would do."""
    store = storage.open_storage(args.storage)
    state = repo.load_state(store.get("index.json"))
    pending = 0
    for r in recipe.load_recipes(Path(args.recipes), set(args.package) or None):
        release = upstream.latest_release(r.repo, r.tag)
        try:
            plan, reason = publisher.plan_package(r, state, release)
        except upstream.NoMatchingAsset as exc:
            print(f"~ {r.name}: {exc}")
            continue
        print(f"{'+' if plan else '='} {r.name}: {reason}")
        pending += bool(plan)
    return 0 if not args.exit_code else (2 if pending else 0)


def _report_warnings(warned: list[str]) -> None:
    """Surface a drifted recipe without failing the run.

    A recipe that fell behind the upstream naming is not a broken publish — the
    last version keeps being served — but it must not disappear into a green run
    either. Each one becomes a warning annotation (it marks the run in the list)
    and a row in the step summary, which is what the run page shows first.
    """
    if not warned:
        return
    in_actions = os.environ.get("GITHUB_ACTIONS") == "true"
    for line in warned:
        print(f"::warning title=Recipe fell behind upstream::{line}" if in_actions else f"warning: {line}")
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if not summary:
        return
    lines = [
        "",
        "### Recipes that no longer match their upstream release",
        "",
        "Nothing was published for these. APT keeps serving the last version, so the "
        "users are not broken — they are not updated either. Fix the `[assets]` pattern "
        "in `packages/<name>.toml`.",
        "",
    ]
    lines += [f"- {line}" for line in warned]
    lines.append("")
    with open(summary, "a", encoding="utf-8") as fh:
        fh.write("\n".join(lines))


def cmd_publish(args: argparse.Namespace) -> int:
    cfg = _config(args.config)
    store = storage.open_storage(args.storage)
    result = publisher.publish(
        cfg,
        Path(args.recipes),
        store,
        private_key=os.environ.get("APT_GPG_PRIVATE_KEY"),
        passphrase=os.environ.get("APT_GPG_PASSPHRASE"),
        only=set(args.package) or None,
        force_index=args.force_index,
        dry_run=args.dry_run,
    )
    print(
        f"published={len(result.published)} skipped={len(result.skipped)} warned={len(result.warned)}"
        f" errors={len(result.errors)} refreshed={len(result.refreshed)}"
    )
    _report_warnings(result.warned)
    # A failing package must not block the others, but the run still has to go red.
    # A drifted recipe is not in ``errors``: it warns and the run stays green.
    return 1 if result.errors else 0


def cmd_yank(args: argparse.Namespace) -> int:
    """Remove one published version from the index and the pool."""
    cfg = _config(args.config)
    publisher.yank(
        cfg,
        storage.open_storage(args.storage),
        args.name,
        args.version,
        private_key=os.environ.get("APT_GPG_PRIVATE_KEY"),
        passphrase=os.environ.get("APT_GPG_PASSPHRASE"),
        key_path=Path(args.key) if args.key else None,
    )
    print("yanked. run 'publish' to republish it with the current recipe")
    return 0


def _export(args: argparse.Namespace, store: storage.Storage, cfg: repo.RepoConfig) -> Path:
    out = Path(args.out)
    data = sitebuild.export_from_storage(
        store, cfg, ROOT / cfg.key_file, out, index=Path(args.index) if args.index else None
    )
    print(f"wrote {out} ({len(data['packages'])} packages)")
    return out


def cmd_site_data(args: argparse.Namespace) -> int:
    """Write site-data.json (the Astro build input) from the published index.json."""
    cfg = _config(args.config)
    _export(args, storage.open_storage(args.storage), cfg)
    return 0


def cmd_upload_site(args: argparse.Namespace) -> int:
    """Upload an already built site/dist/ (no Node needed)."""
    sitebuild.upload(storage.open_storage(args.storage), Path(args.dist))
    return 0


def cmd_publish_site(args: argparse.Namespace) -> int:
    """Export data, build the Astro site (npm ci && npm run build) and upload it."""
    cfg = _config(args.config)
    store = storage.open_storage(args.storage)
    out = _export(args, store, cfg)
    dist = sitebuild.build(ROOT / "site", data=out)
    sitebuild.upload(store, dist)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="aptrepo", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    def common(p: argparse.ArgumentParser, with_config: bool = False) -> None:
        p.add_argument("--recipes", default=str(ROOT / "packages"))
        p.add_argument("--storage", default="r2", help="'r2' or 'dir:PATH'")
        p.add_argument("package", nargs="*", help="limit to these packages")
        if with_config:
            p.add_argument("--config", default=str(ROOT / "repo.toml"))

    p_check = sub.add_parser("check", help="validate recipes and licences (offline)")
    p_check.add_argument("--recipes", default=str(ROOT / "packages"))
    p_check.set_defaults(func=cmd_check)

    p_plan = sub.add_parser("plan", help="show what would be published")
    common(p_plan)
    p_plan.add_argument("--exit-code", action="store_true", help="exit 2 when work is pending")
    p_plan.set_defaults(func=cmd_plan)

    p_yank = sub.add_parser("yank", help="remove one published version from the index and the pool")
    p_yank.add_argument("name")
    p_yank.add_argument("version", help="the exact Debian version, e.g. 1.4.0-0~ppa2")
    p_yank.add_argument("--storage", default="r2", help="'r2' or 'dir:PATH'")
    p_yank.add_argument("--config", default=str(ROOT / "repo.toml"))
    p_yank.add_argument("--key", help="path to the public key (default: the one in repo.toml)")
    p_yank.set_defaults(func=cmd_yank)

    p_pub = sub.add_parser("publish", help="build, sign and upload")
    common(p_pub, with_config=True)
    p_pub.add_argument("--dry-run", action="store_true")
    p_pub.add_argument("--force-index", action="store_true", help="re-render and re-sign even if nothing changed")
    p_pub.set_defaults(func=cmd_publish)

    default_out = str(ROOT / sitebuild.DATA_PATH)

    def site_data_args(p: argparse.ArgumentParser) -> None:
        p.add_argument("--storage", default="r2", help="'r2' or 'dir:PATH'; index.json is read from here")
        p.add_argument("--config", default=str(ROOT / "repo.toml"))
        p.add_argument("--index", help="read this local index.json instead of the storage")
        p.add_argument("--out", default=default_out, help="where to write site-data.json")

    p_data = sub.add_parser("site-data", help="export site-data.json for the Astro site")
    site_data_args(p_data)
    p_data.set_defaults(func=cmd_site_data)

    p_up = sub.add_parser("upload-site", help="upload a built site/dist/ (refuses apt paths)")
    p_up.add_argument("dist", help="build output, normally site/dist")
    p_up.add_argument("--storage", default="r2", help="'r2' or 'dir:PATH'")
    p_up.set_defaults(func=cmd_upload_site)

    p_site = sub.add_parser("publish-site", help="export data, build the site with npm and upload it")
    site_data_args(p_site)
    p_site.set_defaults(func=cmd_publish_site)

    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except (RuntimeError, ValueError, OSError, recipe.RecipeError, upstream.UpstreamError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
