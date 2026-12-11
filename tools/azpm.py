#!/usr/bin/env python3
# Copyright 2026 AzoraLabs
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

#
"""azpm — the Azora Engine package manager / resolver.

Reads the workspace and every package.azon manifest, then resolves what a
project needs from its `import engine[.x]` statements: the transitive package
closure, the source directories to stage, and the native frameworks/libs to
link. This replaces the hard-coded dependency graph and framework list that
used to live in tools/build.sh.

Usage:
  azpm.py resolve <project_dir>   # staging + native link plan (machine readable)
  azpm.py frameworks <project_dir>
  azpm.py libs <project_dir>
  azpm.py graph                   # print the whole package dependency graph
"""

from __future__ import annotations

import json
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import azon  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
IMPORT_RE = re.compile(r"^\s*(?:export\s+)?import\s+(engine(?:\.[A-Za-z_][A-Za-z0-9_]*)*)\b")
LEGACY_GAME_BINDING = re.compile(r"\b(?:fin|var|let)\s+game\s*(?::\s*GameConfig\b|=\s*GameConfig\s*\()")
AZORA_SOURCE_TOKEN = re.compile(r'''//[^\n]*|/\*|"""[\s\S]*?"""|"(?:\\.|\$\{[^}]*\}|[^"\\])*"|'(?:\\.|[^'\\])*'|[{}]''')
BLOCK_COMMENT_MARKER = re.compile(r"/\*|\*/")


def load_manifest(path: str) -> dict:
    with open(path, encoding="utf-8") as source:
        text = source.read()
    return json.loads(text) if text.lstrip().startswith("{") else azon.loads(text)


def has_legacy_game_config(source: str) -> bool:
    """Recognize the old documented GameConfig binding at file scope."""
    scope_depth = 0
    top_level = []
    end = 0
    while token := AZORA_SOURCE_TOKEN.search(source, end):
        if scope_depth == 0:
            top_level.append(source[end:token.start()])
        text = token.group()
        end = token.end()
        if text == "/*":
            comment_depth = 1
            for marker in BLOCK_COMMENT_MARKER.finditer(source, end):
                comment_depth += 1 if marker.group() == "/*" else -1
                if comment_depth == 0:
                    end = marker.end()
                    break
            if comment_depth:
                end = len(source)
        elif text == "{":
            scope_depth += 1
            top_level.append(";")
        elif text == "}":
            scope_depth = max(0, scope_depth - 1)
        elif scope_depth == 0 and not text.startswith("//"):
            top_level.append(";")
    if scope_depth == 0:
        top_level.append(source[end:])
    return LEGACY_GAME_BINDING.search(" ".join(top_level)) is not None


def azora_string(value: str) -> str:
    value = "".join(c for c in value if c >= " " or c in "\t\n\r\b\f")
    return json.dumps(value, ensure_ascii=False).replace("$", r"\$")


def scene_game_entry(project_dir: str, entry_file: str, project: dict) -> str:
    arguments = []
    path = os.path.join(project_dir, "src", entry_file)
    if os.path.isfile(path):
        with open(path, encoding="utf-8") as source:
            if has_legacy_game_config(source.read()):
                arguments.append("game")
    for key, parameter in (("name", "projectName"), ("scene", "projectScene")):
        value = project.get(key)
        if isinstance(value, str) and value.strip():
            arguments.append(f"{parameter}: {azora_string(value.strip())}")
    use_camera = project.get("useSceneCamera")
    if isinstance(use_camera, bool):
        arguments.append(f"useSceneCamera: {'true' if use_camera else 'false'}")
    return f"react func main() {{ runSceneGame({', '.join(arguments)}) }}"


class Package:
    def __init__(self, path: str, manifest: dict):
        pkg = manifest.get("package", {})
        self.dir = path
        self.name = pkg.get("name") or os.path.basename(path)
        self.module = pkg.get("module", "")
        self.kind = pkg.get("kind", "core")
        self.dependencies = manifest.get("dependencies") or {}
        self.deps = list(self.dependencies)
        self.shared_sources = list(pkg.get("sharedSources") or [])
        native = manifest.get("native") or {}
        self.frameworks = list(native.get("frameworks") or [])
        self.libs = list(native.get("libs") or [])

    @property
    def src_dir(self) -> str:
        return os.path.join(self.dir, "src")

    @property
    def stage_dir(self) -> str:
        # engine.render -> engine/render ; engine -> engine ; engine.app -> engine/app
        return self.module.replace(".", "/") if self.module else ""


class Workspace:
    def __init__(self, root: str = ROOT):
        self.root = root
        ws = azon.load(os.path.join(root, "workspace.azon"))
        self.packages: dict[str, Package] = {}
        self.by_module: dict[str, Package] = {}
        for member in ws.get("members", []):
            manifest_path = os.path.join(root, member, "package.azon")
            if not os.path.exists(manifest_path):
                continue
            pkg = Package(os.path.join(root, member), load_manifest(manifest_path))
            self.packages[pkg.name] = pkg
            if pkg.module:
                self.by_module[pkg.module] = pkg

    def package_for_module(self, module: str) -> Package | None:
        # exact match, then walk up (engine.render.webgl -> engine.render)
        parts = module.split(".")
        while parts:
            pkg = self.by_module.get(".".join(parts))
            if pkg is not None:
                return pkg
            parts.pop()
        return None

    def closure(self, roots: list[str]) -> list[Package]:
        """Transitive dependency closure of the given package names, in
        dependency-first (topological) order."""
        ordered: list[Package] = []
        seen: set[str] = set()

        def visit(name: str) -> None:
            if name in seen:
                return
            seen.add(name)
            pkg = self.packages.get(name)
            if pkg is None:
                raise SystemExit(f"azpm: unknown package '{name}'")
            for dep in pkg.deps:
                visit(dep)
            ordered.append(pkg)

        for r in roots:
            visit(r)
        return ordered

    def project_roots(self, project_dir: str) -> list[str]:
        src = os.path.join(project_dir, "src")
        modules: list[str] = []
        if os.path.isdir(src):
            for fn in sorted(os.listdir(src)):
                if not fn.endswith(".az"):
                    continue
                with open(os.path.join(src, fn), encoding="utf-8") as fh:
                    for line in fh:
                        m = IMPORT_RE.match(line)
                        if m:
                            modules.append(m.group(1))
        roots: list[str] = []
        for mod in modules:
            pkg = self.package_for_module(mod)
            if pkg and pkg.name not in roots:
                roots.append(pkg.name)
        # A project that imports nothing engine-specific still gets the facade,
        # matching the old `import engine` == everything default.
        if not roots:
            facade = self.by_module.get("engine")
            if facade:
                roots.append(facade.name)
        return roots

    def project_dependencies(self, directory: str, dependencies: dict) -> list[str]:
        for name, config in dependencies.items():
            if name in self.packages:
                continue
            if not isinstance(config, dict) or not config.get("path"):
                raise SystemExit(f"azpm: local package '{name}' requires a path")
            path = os.path.realpath(os.path.join(directory, config["path"]))
            manifest = os.path.join(path, "package.azon")
            if not os.path.isfile(manifest):
                raise SystemExit(f"azpm: missing manifest for '{name}' at {manifest}")
            pkg = Package(path, load_manifest(manifest))
            if pkg.name != name or not pkg.module or pkg.module in self.by_module:
                raise SystemExit(f"azpm: invalid name or duplicate module for local package '{name}'")
            self.packages[name] = pkg
            self.by_module[pkg.module] = pkg
            self.project_dependencies(path, pkg.dependencies)
        return list(dependencies)

    def resolve(self, project_dir: str) -> list[Package]:
        manifest = os.path.join(project_dir, "azora.azon")
        dependencies = load_manifest(manifest).get("dependencies", {}) if os.path.isfile(manifest) else {}
        explicit = self.project_dependencies(project_dir, dependencies)
        return self.closure(explicit + self.project_roots(project_dir))


def _cmd_resolve(ws: Workspace, project_dir: str) -> None:
    pkgs = ws.resolve(project_dir)
    manifest = os.path.join(project_dir, "azora.azon")
    # The project's entry file (azora.azon project.entry), main.az when it names none.
    settings = load_manifest(manifest) if os.path.isfile(manifest) else {}
    project = settings.get("project", {})
    entry_file = project.get("entry", "main.az") if isinstance(project, dict) else "main.az"
    if not isinstance(entry_file, str) or not entry_file.endswith(".az") or "/" in entry_file:
        raise SystemExit(f"azpm: project.entry must name an .az file in src, not {entry_file!r}")
    print(f"ENTRY\t{entry_file}")
    if "azora-game" in settings.get("dependencies", {}):
        entry = os.path.join(ws.packages["azora-game"].dir, "entrypoint.az")
        print(f"ENTRYPOINT\t{entry}\t{scene_game_entry(project_dir, entry_file, project if isinstance(project, dict) else {})}")
    frameworks: list[str] = []
    libs: list[str] = []
    for pkg in pkgs:
        print(f"STAGE\t{pkg.src_dir}\t{pkg.stage_dir}")
        for relative in pkg.shared_sources:
            path = os.path.join(pkg.dir, relative)
            if not os.path.isfile(path) or not path.endswith(".az"):
                raise SystemExit(f"azpm: shared Azora source not found: {path}")
            print(f"SOURCE\t{path}\t{pkg.stage_dir}")
        for f in pkg.frameworks:
            if f not in frameworks:
                frameworks.append(f)
        for l in pkg.libs:
            if l not in libs:
                libs.append(l)
    for f in frameworks:
        print(f"FRAMEWORK\t{f}")
    for l in libs:
        print(f"LIB\t{l}")


def _cmd_frameworks(ws: Workspace, project_dir: str) -> None:
    fs: list[str] = []
    for pkg in ws.resolve(project_dir):
        for f in pkg.frameworks:
            if f not in fs:
                fs.append(f)
    print(" ".join(fs))


def _cmd_libs(ws: Workspace, project_dir: str) -> None:
    ls: list[str] = []
    for pkg in ws.resolve(project_dir):
        for l in pkg.libs:
            if l not in ls:
                ls.append(l)
    print(" ".join(ls))


def _cmd_graph(ws: Workspace) -> None:
    for name in sorted(ws.packages):
        pkg = ws.packages[name]
        deps = ", ".join(pkg.deps) if pkg.deps else "(none)"
        print(f"{name}  [{pkg.module}]  ->  {deps}")


def main(argv: list[str]) -> int:
    if not argv:
        print(__doc__.strip(), file=sys.stderr)
        return 2
    ws = Workspace()
    cmd = argv[0]
    if cmd == "graph":
        _cmd_graph(ws)
        return 0
    if cmd in ("resolve", "frameworks", "libs"):
        if len(argv) != 2:
            print(f"usage: azpm.py {cmd} <project_dir>", file=sys.stderr)
            return 2
        project = os.path.abspath(argv[1])
        {"resolve": _cmd_resolve, "frameworks": _cmd_frameworks, "libs": _cmd_libs}[cmd](ws, project)
        return 0
    print(f"azpm: unknown command '{cmd}'", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
