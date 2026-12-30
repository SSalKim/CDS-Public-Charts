"""Every R2 write must take its key from ``public_charts/r2_keys.py``.

``KeyGuard`` reads the production sources without running them, so a write that no other test reaches
is checked too. The four times a new object was refused in production (#111, #124, #134, #146) are
replayed below.
"""
import ast
from functools import lru_cache
from pathlib import Path
import unittest
from unittest.mock import patch

from public_charts import r2, r2_keys
from public_charts.r2_keys import Kind, R2Error

ROOT = Path(__file__).resolve().parents[1]
HELP = "declare the object in public_charts/r2_keys.py and build its key from there"


def production_sources():
    paths = [*ROOT.glob("*.py"), *ROOT.glob("public_charts/**/*.py")]
    return {path.relative_to(ROOT).as_posix(): path.read_text(encoding="utf-8") for path in paths}


class Module:
    def __init__(self, path, text):
        self.path, self.tree = path, ast.parse(text)
        self.name = path[:-len(".py")].replace("/", ".").removesuffix(".__init__")
        self.package = self.name if path.endswith("__init__.py") else self.name.rpartition(".")[0]
        self.parents, self.imports = {}, {}
        for node in ast.walk(self.tree):
            for child in ast.iter_child_nodes(node):
                self.parents[child] = node
            if isinstance(node, ast.Import):
                for item in node.names:
                    self.imports[item.asname or item.name] = (item.name, None)
            elif isinstance(node, ast.ImportFrom):
                base = self.package.split(".")[:len(self.package.split(".")) - node.level + 1] if node.level else []
                source = ".".join([*base, *([node.module] if node.module else [])])
                for item in node.names:
                    self.imports[item.asname or item.name] = (source, item.name)
        self.functions = {node.name: node for node in self.tree.body if isinstance(node, ast.FunctionDef)}
        self.values = assignments(self.tree)

    def scope(self, node):
        """The functions around ``node``, innermost first."""
        found = []
        while node in self.parents:
            node = self.parents[node]
            if isinstance(node, (ast.FunctionDef, ast.Lambda)):
                found.append(node)
        return found


@lru_cache(maxsize=None)
def assignments(owner):
    """{name: [assigned expressions]}; None where a value cannot be followed (unpacking, loops, with)."""
    found = {}
    for node in owner.body if isinstance(owner.body, list) else [owner.body]:
        for item in ast.walk(node):
            if isinstance(item, (ast.Assign, ast.AnnAssign, ast.NamedExpr)):
                for target in item.targets if isinstance(item, ast.Assign) else [item.target]:
                    if isinstance(target, ast.Name):
                        found.setdefault(target.id, []).append(item.value)
            if isinstance(item, ast.Name) and isinstance(item.ctx, ast.Store):
                found.setdefault(item.id, [])
    return {name: values or [None] for name, values in found.items()}


parsed = lru_cache(maxsize=None)(Module)


class Untraced(Exception):
    pass


class PassedIn(Exception):
    """The key is a parameter: the callers of ``function`` are the writes."""

    def __init__(self, function, name):
        self.function, self.name = function, name


class KeyGuard:
    def __init__(self, sources):
        self.modules = {module.name: module for module in (parsed(*item) for item in sources.items())
                        if module.name != "public_charts.r2_keys"}
        self.writes = 0

    def lookup(self, module, name):
        """What a module-level name is: a Kind, a declared key, ("function", module, node), or expressions."""
        if module == "public_charts.r2_keys":
            return getattr(r2_keys, name, None)
        source = self.modules.get(module)
        if source is None:
            return None
        if name in source.functions:
            return "function", source, source.functions[name]
        if name in source.values:
            values = source.values[name]
            return self.target(values[0], source) if len(values) == 1 else None
        if name in source.imports:
            origin, attribute = source.imports[name]
            return self.lookup(origin, attribute) if attribute else None
        return None

    def target(self, expression, module):
        if isinstance(expression, ast.Constant):
            return expression.value
        if isinstance(expression, ast.Name):
            return self.lookup(module.name, expression.id)
        if isinstance(expression, ast.Attribute) and isinstance(expression.value, ast.Name):
            origin, attribute = module.imports.get(expression.value.id, (None, None))
            if origin:
                return self.lookup(f"{origin}.{attribute}".strip(".") if attribute else origin, expression.attr)
        return None

    def trace(self, expression, module, scope, given=None):
        """Return when ``expression`` can only be a declared key; raise Untraced or PassedIn otherwise."""
        given = given or {}
        if isinstance(expression, ast.IfExp):
            self.trace(expression.body, module, scope, given)
            return self.trace(expression.orelse, module, scope, given)
        if isinstance(expression, ast.Subscript) and isinstance(expression.value, ast.Name):
            for function in scope:
                for value in assignments(function).get(expression.value.id, ()):
                    entries = dict(zip([getattr(key, "value", None) for key in value.keys], value.values)) \
                        if isinstance(value, ast.Dict) else {}
                    if getattr(expression.slice, "value", None) in entries:
                        return self.trace(entries[expression.slice.value], module, scope, given)
        if isinstance(expression, ast.Name):
            for function in scope:
                values = assignments(function).get(expression.id)
                if values:
                    if None in values:
                        break
                    for value in values:
                        self.trace(value, module, scope, given)
                    return None
                if expression.id in [argument.arg for argument in (*function.args.args, *function.args.kwonlyargs)]:
                    raise PassedIn(function, expression.id)
        if isinstance(expression, ast.Call):
            return self.trace_call(expression, module, given)
        value = self.target(expression, module) if isinstance(expression, (ast.Name, ast.Attribute, ast.Constant)) else None
        if isinstance(value, str) and r2_keys.PATTERN.fullmatch(value):
            return None
        raise Untraced(ast.unparse(expression))

    def trace_call(self, call, module, given):
        target = self.target(call.func, module)
        if any(isinstance(argument, ast.Starred) for argument in call.args) or any(not item.arg for item in call.keywords):
            raise Untraced(ast.unparse(call))
        if isinstance(target, Kind):
            arguments = {**dict(zip(target.names, call.args)), **{item.arg: item.value for item in call.keywords}}
            if set(arguments) != set(target.names) or len(call.args) + len(call.keywords) != len(target.names):
                raise Untraced(f"{ast.unparse(call)} (fields: {', '.join(target.names)})")
            for name, argument in arguments.items():
                if isinstance(argument, ast.Name):
                    argument = given.get(argument.id, argument)
                if isinstance(argument, ast.Constant):
                    field = target.fields[name]
                    if not r2_keys.re.fullmatch(field.regex, field.to_text(argument.value)):
                        raise Untraced(f"{ast.unparse(call)} ({name}={argument.value!r} is not declared)")
            return None
        if isinstance(target, tuple):
            _, owner, function = target
            names = [argument.arg for argument in function.args.args]
            bound = {**dict(zip(names, call.args)), **{item.arg: item.value for item in call.keywords}}
            bound = {name: given.get(getattr(value, "id", None), value) for name, value in bound.items()}
            results = [node.value for node in ast.walk(function) if isinstance(node, ast.Return)]
            if results:
                for result in results:
                    try:
                        self.trace(result, owner, [function], bound)
                    except PassedIn:
                        raise Untraced(ast.unparse(call)) from None
                return None
        raise Untraced(ast.unparse(call))

    def problems(self):
        found = []
        wrappers, queue = set(), []
        for module in self.modules.values():
            for node in ast.walk(module.tree):
                if not isinstance(node, ast.Call):
                    continue
                name = getattr(node.func, "attr", None)
                if name == "put_multipart" or name == "put" and any(item.arg == "cache_control" for item in node.keywords):
                    queue.append((module, node, 0, "key"))
        while queue:
            module, call, index, parameter = queue.pop()
            key = next((item.value for item in call.keywords if item.arg == parameter),
                       call.args[index] if index < len(call.args) else None)
            where = f"{module.path}:{call.lineno}"
            self.writes += 1
            try:
                self.trace(key, module, module.scope(call))
            except Untraced as error:
                found.append(f"{where}: the R2 key {error} is not from r2_keys; {HELP}")
            except PassedIn as passed:
                # Storage classes forward ``put``; whoever calls them is a write of its own.
                if getattr(passed.function, "name", None) in (None, "put") or passed.function in wrappers:
                    if getattr(passed.function, "name", None) is None:
                        found.append(f"{where}: a lambda hides the R2 key; {HELP}")
                    continue
                wrappers.add(passed.function)
                names = [argument.arg for argument in passed.function.args.args]
                method = names[:1] == ["self"]
                for other in self.modules.values():
                    for node in ast.walk(other.tree):
                        if isinstance(node, ast.Call) and passed.function.name == getattr(
                                node.func, "attr", getattr(node.func, "id", None)):
                            queue.append((other, node, names.index(passed.name) - method, passed.name))
        roots = tuple({(kind.template if isinstance(kind, Kind) else kind).split("/")[0] + "/"
                       for kind in r2_keys.KINDS.values()})
        for module in self.modules.values():
            for node in ast.walk(module.tree):
                if (isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value.startswith(roots)
                        and not isinstance(module.parents.get(node), ast.Expr)):
                    found.append(f"{module.path}:{node.lineno}: {node.value!r} spells an R2 key by hand; {HELP}")
        return found


class GuardTests(unittest.TestCase):
    def setUp(self):
        self.sources = production_sources()

    def changed(self, path, old, new):
        self.assertEqual(self.sources[path].count(old), 1, (path, old))
        return KeyGuard({**self.sources, path: self.sources[path].replace(old, new)}).problems()

    def test_every_r2_write_takes_its_key_from_the_registry(self):
        guard = KeyGuard(self.sources)
        self.assertEqual(guard.problems(), [])
        self.assertGreaterEqual(guard.writes, 25)   # it found the writes, not an empty tree

    def test_replay_111_a_longer_revision(self):
        # The pack's revision grew "-<stations hash>" and the rule still ended after 12 digits.
        # Building the key now fails, so the collector tests that publish or repack a pack fail with it.
        old = Kind("meteogram/station/{model}/{cycle}.{rev}.json", model=r2_keys.MODEL, cycle=r2_keys.CYCLE, rev=r2_keys.REV)
        self.assertEqual(old("gfs", "2026121800", "0123456789ab"), "meteogram/station/gfs/2026121800.0123456789ab.json")
        with self.assertRaises(R2Error):
            old("gfs", "2026121800", "0123456789ab-01234567")

    def test_replay_124_keys_built_beside_the_registry(self):
        found = self.changed("public_charts/ecmwf_stage.py", "return r2_keys.STAGE_ECMWF_LEAD(cycle, kind, lead)",
                             'return f"stage/ecmwf/{cycle}/{kind}-{lead:03}.npz"')
        self.assertEqual(sum("ecmwf_ingest.py" in item for item in found), 4, found)   # every lead upload
        found = self.changed("public_charts/ecmwf_stage.py", "return r2_keys.STAGE_ECMWF_LEAD(cycle, kind, lead)",
                             'return f"{PREFIX}{cycle}/{kind}-{lead:03}.npz"')
        self.assertEqual(sum("ecmwf_ingest.py" in item for item in found), 4, found)

    def test_replay_134_a_new_kind_of_observation_and_the_grib_stage(self):
        with patch.dict(r2_keys.VERIFY_OBS.fields, kind=r2_keys.Field(r"asos|sonde")):
            found = KeyGuard(self.sources).problems()
        self.assertEqual(len(found), 1, found)
        self.assertIn("kind='tastat' is not declared", found[0])
        found = self.changed("public_charts/grib_stage.py", "return r2_keys.STAGE_GRIB(model, cycle, hour)",
                             'return f"stage/grib/{model}/{cycle}/f{int(hour):03}.npz"')
        self.assertTrue(any("grib_stage.py" in item and "R2 key f'stage/grib/" in item for item in found), found)

    def test_replay_146_a_new_status_file(self):
        found = self.changed("public_charts/schedule_history.py", "KEY = STATUS_SCHEDULE", 'KEY = "status/timetable.json"')
        self.assertEqual(len(found), 2, found)   # the write and the literal
        # A folder nobody declared, written through a helper from another module.
        found = self.changed("public_charts/verify/job.py", "SUMMARY_KEY = r2_keys.VERIFY_SUMMARY",
                             'SUMMARY_KEY = "report/" + "summary.json"')
        self.assertEqual(len(found), 1, found)

    def test_an_undeclared_name_in_the_registry_module_is_a_finding(self):
        found = self.changed("public_charts/heartbeat.py", "KEY = STATUS_COORDINATOR", "KEY = r2_keys.STATUS_MISSING")
        self.assertEqual(len(found), 1, found)


class RegistryTests(unittest.TestCase):
    # One real name of every kind, as the viewer and the Worker read them (12-22). Renaming one breaks them.
    PUBLISHED = {
        "manifest/index.json": r2_keys.MANIFEST_INDEX,
        "manifest/runs/gfs/2026122100.0123456789abcdef.json": r2_keys.MANIFEST_RUN("gfs", "2026122100", "0123456789abcdef"),
        "charts/gfs/2026122100/gfs_asia_gph500_s006_2026122100_0123456789abcdef.webp":
            r2_keys.CHART_IMAGE("gfs", "2026122100", "gfs_asia_gph500_s006_2026122100_0123456789abcdef.webp"),
        "charts/pack/20261223/0123456789abcdef.bin": r2_keys.CHART_PACK("20261223", "0123456789abcdef"),
        "ensemble/index.json": r2_keys.ENSEMBLE_INDEX,
        "ensemble/aifsens/2026122900.0123456789abcdef.json": r2_keys.ENSEMBLE_RUN("aifsens", "2026122900", "0123456789abcdef"),
        "state/state.json.gz": r2_keys.STATE("state.json"),
        "state/manifest.json.gz": r2_keys.STATE("manifest.json"),
        "verify/stations-weathernext.json": r2_keys.VERIFY_STATIONS_WITH("weathernext"),
        "state/verify/weathernext/2026122200.json.gz": r2_keys.STATE_GUEST_FORECAST("weathernext", "2026122200"),
        "state/verify/upper/weathernext/2026122200.bin.gz": r2_keys.STATE_GUEST_UPPER("weathernext", "2026122200"),
        "state/verify/upper/weathernext/2026111800/f012.npz": r2_keys.STATE_GUEST_FIELDS("weathernext", "2026111800", 12),
        "state/meteogram/weathernext/2026122200.bin": r2_keys.STATE_GUEST_GRID("weathernext", "2026122200"),
        "state/charts/weathernext/2026122212/006_gph500_asia.webp": r2_keys.STATE_CHART_IMAGE("weathernext", "2026122212", "006_gph500_asia"),
        "state/charts/weathernext/2026122412/wn3_asia_gph500_s006_2026122412_0123456789abcdef.webp":
            r2_keys.STATE_CHART_IMAGE("weathernext", "2026122412", "wn3_asia_gph500_s006_2026122412_0123456789abcdef"),
        "state/charts/weathernext/index.json": r2_keys.STATE_CHART_INDEX("weathernext"),
        "state/charts/weathernext/usage.json": r2_keys.STATE_CHART_USAGE("weathernext"),
        "state/charts/weathernext/2026122212/error07.txt": r2_keys.STATE_CHART_ERROR("weathernext", "2026122212", "07"),
        "state/charts/weathernext/2026122212/f360.npz": r2_keys.STATE_CHART_FIELDS("weathernext", "2026122212", 360),
        "status/releases.json": r2_keys.STATUS_RELEASES,
        "status/coordinator.json": r2_keys.STATUS_COORDINATOR,
        "status/schedule.json": r2_keys.STATUS_SCHEDULE,
        "meteogram/index.json": r2_keys.METEOGRAM_INDEX,
        "meteogram/stations.json": r2_keys.METEOGRAM_STATIONS,
        "meteogram/dem.0123456789ab.bin": r2_keys.METEOGRAM_DEM("0123456789ab"),
        "meteogram/analysis/kim.0123456789ab.bin": r2_keys.METEOGRAM_ANALYSIS("kim", "0123456789ab"),
        "meteogram/obs.json": r2_keys.METEOGRAM_OBS_INDEX,
        "meteogram/sondes.json.gz": r2_keys.METEOGRAM_SONDES,
        "meteogram/obs/0123456789ab.bin": r2_keys.METEOGRAM_OBS("0123456789ab"),
        "meteogram/obs/stations.0123456789ab.json": r2_keys.METEOGRAM_OBS_STATIONS("0123456789ab"),
        "meteogram/grid/kim/2026122100.0123456789ab.bin": r2_keys.METEOGRAM_GRID("kim", "2026122100", "0123456789ab"),
        "meteogram/station/kim/2026122100.0123456789ab.json": r2_keys.METEOGRAM_PACK("kim", "2026122100", "0123456789ab"),
        "meteogram/station/kim/2026122100.0123456789ab-01234567.json":
            r2_keys.METEOGRAM_PACK("kim", "2026122100", "0123456789ab-01234567"),
        "verify/index.json": r2_keys.VERIFY_INDEX,
        "verify/summary.json": r2_keys.VERIFY_SUMMARY,
        "verify/stations.json": r2_keys.VERIFY_STATIONS,
        "verify/station/47108.json": r2_keys.VERIFY_STATION("47108"),
        "verify/sonde/47102.json": r2_keys.VERIFY_SONDE("47102"),
        "verify/station-daily/sonde-rank/20261218.json.gz": r2_keys.VERIFY_STATION_DAILY("sonde-rank", "20261218"),
        "verify/station-daily/rank/20261218.json.gz": r2_keys.VERIFY_STATION_DAILY("rank", "20261218"),
        "verify/obs/asos/20261221.json.gz": r2_keys.VERIFY_OBS("asos", "20261221"),
        "verify/obs/sonde/20261221.json.gz": r2_keys.VERIFY_OBS("sonde", "20261221"),
        "verify/obs/tastat/20261221.json.gz": r2_keys.VERIFY_OBS("tastat", "20261221"),
        "verify/forecast/20261221.json.gz": r2_keys.VERIFY_FORECAST("20261221"),
        "verify/dewpoint/aigfs/2026122100.json.gz": r2_keys.VERIFY_DEWPOINT("aigfs", "2026122100"),
        "verify/daily/20261221.json.gz": r2_keys.VERIFY_DAILY("20261221"),
        "verify/upper/icon/2026122100.0123456789ab.bin.gz": r2_keys.VERIFY_UPPER("icon", "2026122100", "0123456789ab"),
        "stage/ecmwf/2026122100/mg-006.npz": r2_keys.STAGE_ECMWF_LEAD("2026122100", "mg", 6),
        "stage/ecmwf/2026122100/asia-360.npz": r2_keys.STAGE_ECMWF_LEAD(cycle="2026122100", kind="asia", lead=360),
        "stage/ecmwf/2026122100/done.json": r2_keys.STAGE_ECMWF_DONE("2026122100"),
        "stage/grib/gfs/2026122100/f006.npz": r2_keys.STAGE_GRIB("gfs", "2026122100", 6),
    }

    def test_published_names_stay_as_they_are_and_are_accepted(self):
        for name, key in self.PUBLISHED.items():
            self.assertEqual(key, name)
            self.assertEqual(r2_keys.check(name), name)
            self.assertTrue(r2.KEY_PATTERN.fullmatch(name), name)
        for name, kind in r2_keys.KINDS.items():    # a new kind adds its line above
            rule = kind.regex if isinstance(kind, Kind) else r2_keys.re.escape(kind)
            self.assertTrue(any(r2_keys.re.fullmatch(rule, key) for key in self.PUBLISHED), name)

    def test_every_declaration_is_part_of_the_rule(self):
        declared = [name for name, value in vars(r2_keys).items() if isinstance(value, Kind)
                    or name.isupper() and isinstance(value, str)]
        self.assertEqual(sorted(declared), sorted(r2_keys.KINDS))

    def test_other_names_are_refused(self):
        for name in ("status/other.json", "manifest/index.json.bak", "charts/gfs/../secret.webp", "state/token.json.gz",
                     "verify/obs/other/20261221.json.gz", "xmanifest/index.json", "manifest/index.json\n", "", "/"):
            with self.subTest(name=name), self.assertRaises(R2Error) as caught:
                r2_keys.check(name, "put")
            self.assertIn("Unexpected R2 object key", str(caught.exception))
            self.assertEqual(caught.exception.details, {"operation": "put"})
        for bad in (("GFS", "2026122100", 6), ("gfs", "20261221", 6), ("gfs", "2026122100", 1000)):
            with self.subTest(bad=bad), self.assertRaises(R2Error):
                r2_keys.STAGE_GRIB(*bad)
        with self.assertRaises(TypeError):
            r2_keys.STAGE_GRIB("gfs", "2026122100")
        self.assertIs(r2.R2Error, R2Error)


if __name__ == "__main__":
    unittest.main()
