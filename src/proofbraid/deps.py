"""Which third-party packages a project declares, and which are installed.

Models invent package names, and an invented name can be registered by an
attacker. So a new import is accepted only when the project declares the
package, and a package that the change itself declares must already be
installed here: otherwise nothing that uses it was really verified.
No network lookup is made. Existing on PyPI would not prove a name is safe.
"""

from __future__ import annotations

import ast
import configparser
import re
from importlib import metadata
from pathlib import Path

try:
    import tomllib
except ImportError:  # Python 3.10
    try:
        from pip._vendor import tomli as tomllib
    except ImportError:
        tomllib = None

# Import name -> distribution, for common packages that are not installed.
# Installed packages are looked up in their own metadata instead.
_ALIASES = {
    "attr": "attrs", "bs4": "beautifulsoup4", "cv2": "opencv-python",
    "crypto": "pycryptodome", "dateutil": "python-dateutil",
    "dotenv": "python-dotenv", "git": "gitpython", "jose": "python-jose",
    "jwt": "pyjwt", "pil": "pillow", "serial": "pyserial",
    "sklearn": "scikit-learn", "yaml": "pyyaml",
}


def normalize(name: str) -> str:
    """PEP 503 name normalization."""
    return re.sub(r"[-_.]+", "-", name).lower()


def _name(spec: object) -> str | None:
    match = re.match(r"\s*([A-Za-z0-9][A-Za-z0-9._-]*)", spec) if isinstance(
        spec, str) else None
    return normalize(match.group(1)) if match else None


def _dict(value: object) -> dict:
    return value if isinstance(value, dict) else {}


def _from_pyproject(text: str) -> list:
    if tomllib is None:
        return []
    data = tomllib.loads(text)
    project, tool = _dict(data.get("project")), _dict(data.get("tool"))
    poetry = _dict(tool.get("poetry"))
    lists = [project.get("dependencies"),
             *_dict(project.get("optional-dependencies")).values(),
             *_dict(data.get("dependency-groups")).values(),
             _dict(tool.get("uv")).get("dev-dependencies"),
             *_dict(_dict(tool.get("pdm")).get("dev-dependencies")).values()]
    specs = [spec for group in lists if isinstance(group, list) for spec in group]
    for table in (poetry, *_dict(poetry.get("group")).values()):
        for key in ("dependencies", "dev-dependencies"):
            specs.extend(n for n in _dict(_dict(table).get(key)) if n != "python")
    return specs


def _from_setup_cfg(text: str) -> list:
    cfg = configparser.ConfigParser(interpolation=None)
    cfg.read_string(text)
    blocks = [cfg.get("options", "install_requires", fallback="")]
    if cfg.has_section("options.extras_require"):
        blocks.extend(cfg["options.extras_require"].values())
    return [line for block in blocks for line in re.split(r"[\n;]", block)]


def _from_setup_py(text: str) -> list:
    return [
        const.value
        for node in ast.walk(ast.parse(text)) if isinstance(node, ast.keyword)
        and node.arg in {"install_requires", "extras_require", "tests_require"}
        for listing in ast.walk(node.value) if isinstance(listing, (ast.List, ast.Tuple))
        for const in listing.elts
        if isinstance(const, ast.Constant) and isinstance(const.value, str)
    ]


def _from_tox(text: str) -> list:
    cfg = configparser.ConfigParser(interpolation=None)
    cfg.read_string(text)
    return [re.sub(r"^\s*[\w,{}!-]+:\s+", "", line)  # drop "py311: " factors
            for section in cfg.sections() if section.startswith("testenv")
            for line in cfg.get(section, "deps", fallback="").splitlines()]


def _from_script(text: str) -> list:
    """Inline script metadata (PEP 723)."""
    block = re.search(r"(?m)^# /// script$\s(?P<body>(^#(| .*)$\s)+)^# ///$", text)
    if tomllib is None or not block:
        return []
    body = "\n".join(line[2:] for line in block["body"].splitlines())
    specs = tomllib.loads(body).get("dependencies")
    return specs if isinstance(specs, list) else []


def _parse(rel: str, text: str) -> set[str]:
    name = Path(rel).name
    try:
        if name == "pyproject.toml":
            specs = _from_pyproject(text)
        elif name == "setup.cfg":
            specs = _from_setup_cfg(text)
        elif name == "setup.py":
            specs = _from_setup_py(text)
        elif name == "tox.ini":
            specs = _from_tox(text)
        elif name.endswith(".py"):
            specs = _from_script(text)
        else:
            specs = text.splitlines()  # comments and options do not match _name
    except (ValueError, SyntaxError, configparser.Error):
        return set()
    return {found for spec in specs if (found := _name(spec))}


def is_manifest(rel: str) -> bool:
    path = Path(rel)
    return (path.name in {"pyproject.toml", "setup.cfg", "setup.py", "tox.ini"}
            or (path.suffix == ".txt" and (
                "requirements" in path.name
                or path.parent.name == "requirements")))


def declared(root: Path, sources: dict[str, str]) -> tuple[set[str], set[str]]:
    """Declared distributions (before, after) the change in ``sources``.

    Manifests are read from the repo root and from every directory above a
    changed file, so packages inside a monorepo see their own manifest.
    """
    folders = {Path(".")}
    for rel in sources:
        folders.update(Path(rel).parents)
    on_disk = set()
    for folder in folders:
        for pattern in ("pyproject.toml", "setup.cfg", "setup.py", "tox.ini",
                        "*requirements*.txt", "requirements/*.txt",
                        "tests/*requirements*.txt"):
            on_disk.update(path.relative_to(root).as_posix()
                           for path in (root / folder).glob(pattern)
                           if path.is_file() and not path.is_symlink())
    scripts = {rel for rel, text in sources.items()
               if rel.endswith(".py") and "# /// script" in text}
    on_disk |= {rel for rel in scripts if (root / rel).is_file()}
    before: set[str] = set()
    after: set[str] = set()
    for rel in on_disk | scripts | {rel for rel in sources if is_manifest(rel)}:
        old = ((root / rel).read_text(encoding="utf-8", errors="replace")
               if rel in on_disk else "")
        names = _parse(rel, old)
        before |= names
        after |= _parse(rel, sources[rel]) if rel in sources else names
    return before, after


def installed(dist: str) -> bool:
    try:
        metadata.distribution(dist)
    except (metadata.PackageNotFoundError, ValueError):
        return False
    return True


def import_problem(module: str, before: set[str], after: set[str],
                   optional: bool = False) -> str | None:
    """Why a new third-party import is not acceptable, or None if it is.

    An ``optional`` import (guarded by ``except ImportError``) need not be
    declared, but the package still has to be a real, installed one.
    """
    top = module.split(".")[0]
    providers = {normalize(name) for name in
                 metadata.packages_distributions().get(top, [])}
    names = providers or {normalize(top), _ALIASES.get(top.lower(), normalize(top))}
    if names & before or (optional and providers):
        return None
    new = names & after
    if new and providers:
        return None
    if new:
        return (f"{sorted(new)[0]} is newly declared but not installed, so this "
                "was not verified; confirm the package is the one you want, "
                "install it, and check again")
    if providers:
        return f"{sorted(providers)[0]} is installed but the project does not declare it"
    return "no such module here, and the project does not declare it"
