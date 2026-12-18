#!/usr/bin/env python3
"""Apply the Nuvio Live overlay to a checkout of the official NuvioTV source.

usage: apply_overlay.py <nuvio-checkout> <build-number> <owner/repo>

Copies overlay/ into the checkout, then makes a handful of small, anchored edits.
Every edit must match exactly once; if upstream moves code around the build stops
here with a message saying which anchor broke, instead of producing a broken app.
"""
from __future__ import annotations

import re
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
APP_ID = "com.nuvio.tv.live"
APP_NAME = "Nuvio Live"


def fail(msg: str) -> None:
    print(f"::error::overlay: {msg}")
    sys.exit(1)


def patch(path: Path, pattern: str, repl, what: str, flags: int = re.S) -> None:
    text = path.read_text(encoding="utf-8")
    matches = list(re.finditer(pattern, text, flags))
    if len(matches) != 1:
        fail(f"{what}: expected 1 match in {path.name}, found {len(matches)} (upstream changed this code)")
    text = re.sub(pattern, repl, text, count=1, flags=flags)
    path.write_text(text, encoding="utf-8")
    print(f"  ok  {what}")


def main() -> None:
    if len(sys.argv) != 4:
        fail(__doc__.strip().splitlines()[2])
    src = Path(sys.argv[1]).resolve()
    build = int(sys.argv[2])
    owner, repo = sys.argv[3].split("/", 1)
    app = src / "app"
    java = app / "src/main/java/com/nuvio/tv"

    # 1. our files
    for f in (ROOT / "overlay").rglob("*"):
        if f.is_file():
            dest = src / f.relative_to(ROOT / "overlay")
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(f, dest)
            print(f"  add {dest.relative_to(src)}")

    # 2. MainActivity: sidebar entry, root route, remote-control hook
    main_kt = java / "MainActivity.kt"
    patch(main_kt, r"^(package [^\n]+\n)",
          r"\1\nimport androidx.compose.material.icons.filled.LiveTv\n",
          "MainActivity: icon import", flags=re.M)
    patch(main_kt, r"(buildSet \{[ \t]*\n([ \t]*)add\(Screen\.Home\.route\))",
          r"\1\n\2add(com.nuvio.tv.live.LiveTv.ROUTE)",
          "MainActivity: Live TV is a root screen")
    patch(main_kt,
          r"(DrawerItem\(\s*route = Screen\.Home\.route,\s*label = strNavHome,\s*icon = Icons\.Default\.Home\s*\)\s*\))",
          r'\1\n                            add(DrawerItem(route = com.nuvio.tv.live.LiveTv.ROUTE, label = "Live TV", icon = Icons.Default.LiveTv))',
          "MainActivity: Live TV in the sidebar")
    patch(main_kt, r"(\n([ \t]*)val navController = rememberNavController\(\)\n)",
          r"\1\2com.nuvio.tv.live.LiveRemoteEffect(navController)\n",
          "MainActivity: Home Assistant remote control")

    # 3. NavHost: the screen itself
    patch(java / "ui/navigation/NuvioNavHost.kt",
          r"(\n([ \t]*)rootComposable\(Screen\.Calendar\.route\) \{)",
          r"\n\2rootComposable(com.nuvio.tv.live.LiveTv.ROUTE) {\n"
          r"\2    com.nuvio.tv.live.LiveTvScreen(onPlay = { route -> navController.navigate(route) })\n"
          r"\2}\n\1",
          "NavHost: Live TV screen")

    # 4. build: own app id (installs next to official Nuvio), versioning, updater source
    gradle = app / "build.gradle.kts"
    text = gradle.read_text(encoding="utf-8")
    m = re.search(r'versionName = "([^"]+)"', text)
    v = re.search(r"versionCode = (\d+)", text)
    if not m or not v:
        fail("build.gradle.kts: versionName/versionCode not found")
    upstream = m.group(1)
    version = f"{upstream}.live.{build}" if "-" in upstream else f"{upstream}-live.{build}"
    code = int(v.group(1)) * 1000 + build % 1000
    patch(gradle, r'(defaultConfig \{\s*\n\s*)applicationId = "com\.nuvio\.tv"',
          rf'\1applicationId = "{APP_ID}"', "gradle: application id")
    patch(gradle, r'versionCode = \d+', f"versionCode = {code}", "gradle: version code")
    patch(gradle, r'versionName = "[^"]+"', f'versionName = "{version}"', "gradle: version name")
    patch(gradle, r'buildConfigField\("String", "GITHUB_OWNER", "\\"NuvioMedia\\""\)',
          f'buildConfigField("String", "GITHUB_OWNER", "\\\\"{owner}\\\\"")', "gradle: updater owner")
    patch(gradle, r'buildConfigField\("String", "GITHUB_REPO", "\\"NuvioTV\\""\)',
          f'buildConfigField("String", "GITHUB_REPO", "\\\\"{repo}\\\\"")', "gradle: updater repo")

    # 5. name on the launcher
    patch(app / "src/main/res/values/strings.xml",
          r'<string name="app_name">[^<]*</string>',
          f'<string name="app_name">{APP_NAME}</string>', "strings: app name")

    out = Path(src / "nuvio-live-version.txt")
    out.write_text(f"{version}\n{code}\n{upstream}\n", encoding="utf-8")
    print(f"overlay applied: {version} (code {code}) on top of Nuvio {upstream}")


if __name__ == "__main__":
    main()
