"""Find reusable nodes in installed Motion templates."""

import json
import os
import tempfile
import zlib
from collections import defaultdict
from hashlib import sha256
from heapq import merge
from pathlib import Path
from threading import Lock
from typing import NamedTuple
from xml.etree import ElementTree as ET
from zipfile import ZIP_DEFLATED, BadZipFile, ZipFile

from .defaults import TemplateParams, collect_channels, identity
from .document import KINDS
from .graph import FACTORY_TYPES, NODE_TAGS, plugin
from .params import integer
from .xmlio import MotionError


DEFAULT_ROOTS = (
    Path('/Applications/Final Cut Pro.app/Contents/PlugIns/MediaProviders/MotionEffect.fxp/Contents/Resources'),
    Path('/Applications/Motion.app/Contents/Resources'),
)


_VERSION = 3
_TYPES = {value.casefold() for value in (*NODE_TAGS, *FACTORY_TYPES.values())}
_ALIASES = {value + 's': value for value in _TYPES} | {'linkbehavior': 'link', 'rigbehaviors': 'rigbehavior'}
_INDEXES = {}
_LOCK = Lock()
_CACHE_ERRORS = (OSError, BadZipFile, ValueError, TypeError, KeyError, IndexError, RuntimeError, EOFError, zlib.error)


class _DamagedIndex(Exception):
    pass


class _Node(NamedTuple):
    ident: str
    name: str
    type: str
    plugin: str | None
    name_key: str
    plugin_key: str
    uuid_key: str
    enabled: bool


class _Index:
    def __init__(self, stamp, files, groups, parameters, archive=None):
        self.stamp = stamp
        self.files = files
        self.groups = groups
        self.parameters = parameters
        self.archive = archive
        self.compiled = {}
        self.token = object()

    def rows(self, group):
        rows = self.groups[group]
        if rows is None:
            try:
                strings, packed = _read_json(self.archive, _member(group))
                rows = []
                for file, order, ident, name, kind, plugin, name_key, plugin_key, uuid, enabled in packed:
                    if type(file) is not int or not 0 <= file < len(self.files) or type(order) is not int:
                        raise ValueError('invalid row position')
                    node = _Node(strings[ident], strings[name], strings[kind], strings[plugin], strings[name_key],
                                 strings[plugin_key], strings[uuid], enabled)
                    rows.append((file, order, node))
            except _CACHE_ERRORS as error:
                raise _DamagedIndex from error
            self.groups[group] = rows
            self.close_if_loaded()
        return rows

    def matching_groups(self, kind):
        return [self.rows(group) for group in self.groups if kind in group]

    def parameter_rows(self, key):
        rows = self.parameters.get(key, ())
        if rows is None:
            try:
                rows = _read_json(self.archive, _parameter_member(key))
                if any(type(file) is not int or not 0 <= file < len(self.files) or not isinstance(version, str)
                       for file, version, _ in rows):
                    raise ValueError('invalid parameter sample')
            except _CACHE_ERRORS as error:
                raise _DamagedIndex from error
            self.parameters[key] = rows
            self.close_if_loaded()
        return rows

    def close_if_loaded(self):
        if None not in self.groups.values() and None not in self.parameters.values():
            self.close()

    def close(self):
        if self.archive is not None:
            self.archive.close()
            self.archive = None


def _member(group):
    return '-'.join(group) + '.json'


def _parameter_member(key):
    return 'parameters-' + sha256(json.dumps(key).encode()).hexdigest() + '.json'


def _bundle_stamp(base, resolved):
    if base not in DEFAULT_ROOTS:
        base = next((root for root in DEFAULT_ROOTS if root.resolve() == resolved), None)
        if base is None:
            return None
    bundle = next((parent for parent in base.parents if parent.suffix == '.app'), None)
    if bundle is None:
        return None
    try:
        stats = [(bundle / 'Contents' / name).stat() for name in ('Info.plist', '_CodeSignature/CodeResources')]
    except OSError:
        return None
    return [[stat.st_ino, stat.st_size, stat.st_mtime_ns] for stat in stats]


def _templates(base, stat_files):
    def walk():
        for directory, folders, files in os.walk(base):
            folders.sort()
            for name in sorted(files):
                yield Path(directory) / name

    entries = {}
    for path in (base,) if base.is_file() else walk():
        if path.suffix.lower() not in KINDS:
            continue
        path = path.resolve()
        key = str(path)
        if key in entries:
            continue
        stamp = None
        if stat_files:
            try:
                stat = path.stat()
            except OSError:
                continue
            stamp = [stat.st_size, stat.st_mtime_ns]
        entries[key] = stamp
    return [[path, stamp] for path, stamp in entries.items()]


def _parse_template(path):
    try:
        root = ET.parse(path).getroot()
    except (ET.ParseError, OSError):
        return (), {}
    if root.tag != 'ozml':
        return (), {}
    factories = {factory.get('id'): factory for factory in root.findall('factory')}
    uuids = {ident: factory.get('uuid', '').casefold() for ident, factory in factories.items()}
    nodes = [(node, node.get('id')) for node in root.iter() if node.tag in NODE_TAGS and node.get('id') is not None]
    known_ids = {ident for _, ident in nodes}
    published = defaultdict(set)
    for target in root.findall('scene/publishSettings/target'):
        path = tuple(target.get('channel', '').removeprefix('./').split('/'))
        published[target.get('object')].add(path)
    rows, samples = [], defaultdict(dict)
    for node, ident in nodes:
        uuid = node.get('pluginUUID', '')
        factory = uuids.get(node.get('factoryID'))
        fallback = 'generator' if node.tag == 'scenenode' and uuid else node.tag
        node_type = FACTORY_TYPES.get(factory, fallback)
        label, effect = node.get('name', ''), plugin(node)
        row = _Node(ident, label, node_type, effect, label.casefold(), (effect or '').casefold(), uuid.casefold(),
                    node.findtext('enabled') != '0')
        rows.append(((node_type.casefold(), node.tag.casefold()), row))
        if (key := identity(node, factory)) is not None:
            if sample := collect_channels(node, node_type, known_ids, factories, published.get(ident, ())):
                samples[key][sample] = None
    return rows, {key: [(root.get('version', ''), row) for row in rows] for key, rows in samples.items()}


def _build(stamp, files, previous=None):
    groups, parameters = defaultdict(list), defaultdict(list)
    unchanged = {}
    if previous is not None:
        current = {path: (index, stat) for index, (path, stat) in enumerate(files)}
        for index, (path, stat) in enumerate(previous.files):
            if (entry := current.get(path)) is not None and entry[1] == stat:
                unchanged[index] = entry[0]
        if unchanged:
            for group in previous.groups:
                for file, order, node in previous.rows(group):
                    if (position := unchanged.get(file)) is not None:
                        groups[group].append((position, order, node))
            for key in previous.parameters:
                for file, version, sample in previous.parameter_rows(key):
                    if (position := unchanged.get(file)) is not None:
                        parameters[key].append((position, version, sample))
    retained = set(unchanged.values())
    for file, (path, _) in enumerate(files):
        if file not in retained:
            rows, samples = _parse_template(path)
            for order, (group, node) in enumerate(rows):
                groups[group].append((file, order, node))
            for key, channels in samples.items():
                parameters[key].extend((file, version, sample) for version, sample in channels)
    if unchanged:
        for rows in groups.values():
            rows.sort()
        for rows in parameters.values():
            rows.sort(key=lambda row: row[0])
    return _Index(stamp, files, groups, parameters)


def _read_json(archive, name):
    return json.loads(archive.read(name))


def _load(path, stamp):
    archive = None
    try:
        archive = ZipFile(path)
        version, saved_stamp, files, groups, parameters = _read_json(archive, 'index.json')
        if version == _VERSION and saved_stamp == stamp:
            if not isinstance(files, list) or any(not isinstance(file, str) for file, _ in files):
                raise ValueError('invalid template list')
            groups = dict.fromkeys(map(tuple, groups))
            if any(len(group) != 2 or any(kind not in _TYPES for kind in group) for group in groups):
                raise ValueError('invalid node groups')
            index = _Index(stamp, files, groups, dict.fromkeys(map(tuple, parameters)), archive)
            index.close_if_loaded()
            return index
    except _CACHE_ERRORS:
        pass
    if archive is not None:
        archive.close()
    return None


def _save(path, index):
    temp = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as file:
            temp = Path(file.name)
            with ZipFile(file, 'w', ZIP_DEFLATED) as archive:
                archive.writestr('index.json', json.dumps([_VERSION, index.stamp, index.files,
                                                          list(index.groups), list(index.parameters)]))
                for group, rows in index.groups.items():
                    strings = {}
                    packed = [[file, order, *(strings.setdefault(value, len(strings)) for value in node[:-1]),
                               node.enabled] for file, order, node in rows]
                    archive.writestr(_member(group), json.dumps([list(strings), packed], separators=(',', ':')))
                for key, rows in index.parameters.items():
                    archive.writestr(_parameter_member(key), json.dumps(rows, separators=(',', ':')))
        temp.replace(path)
        temp = None
    except OSError:
        pass
    finally:
        if temp is not None:
            try:
                temp.unlink()
            except OSError:
                pass


def _cache_path():
    return Path(os.environ.get('MOTIONKIT_CACHE') or Path.home() / 'Library' / 'Caches' / 'MotionKit').expanduser()


def _root_index(base, cache, select):
    resolved = base.resolve()
    key = sha256(os.fsencode(resolved)).hexdigest()
    path = cache / ('donors-' + key + '.zip')
    stamp = _bundle_stamp(base, resolved)
    files = _templates(base, stat_files=True) if stamp is None else None
    previous = _INDEXES.get(path)
    if previous is not None and previous.stamp != stamp:
        del _INDEXES[path]
        previous.close()
        previous = None
    if previous is None:
        previous = _load(path, stamp)
    try:
        if previous is not None and (files is None or files == previous.files):
            matches = select(previous)
            _INDEXES[path] = previous
            return previous, matches
        index = _build(stamp, files if files is not None else _templates(base, stat_files=False), previous)
    except _DamagedIndex:
        _INDEXES.pop(path, None)
        previous.close()
        previous = None
        index = _build(stamp, files if files is not None else _templates(base, stat_files=False))
    if previous is not None:
        previous.close()
    _INDEXES[path] = index
    _save(path, index)
    return index, select(index)


def prepare():
    """Index the installed templates now, so that the first search does not have to."""
    cache = _cache_path()
    with _LOCK:
        for base in DEFAULT_ROOTS:
            if base.exists():
                _root_index(base, cache, lambda index: None)


def parameter_defaults(node, factory_uuid):
    key = identity(node, factory_uuid)
    if key is None:
        return None
    cache = _cache_path()
    indexes = []
    with _LOCK:
        for base in DEFAULT_ROOTS:
            if base.exists():
                index, rows = _root_index(base, cache, lambda index: index.parameter_rows(key))
                if rows:
                    indexes.append(index)
        if not indexes:
            return None
        compiled = indexes[0].compiled
        tokens = tuple(index.token for index in indexes)
        previous = compiled.get(key)
        if previous is None or previous[0] != tokens:
            samples = ((version, sample) for index in indexes for _, version, sample in index.parameter_rows(key))
            previous = compiled[key] = (tokens, TemplateParams(samples))
        return previous[1]


def find_donors(kind, name=None, roots=None, limit=50) -> list[dict]:
    if not isinstance(kind, str) or not kind.strip():
        raise MotionError('kind must name a Motion node type')
    kind = kind.strip().casefold().replace(' ', '')
    kind = _ALIASES.get(kind, kind)
    if kind not in _TYPES:
        raise MotionError(f'Unknown donor kind: {kind}')
    if name is not None and not isinstance(name, str):
        raise MotionError('name must be text')
    term = name.casefold() if name else None
    integer(limit, 'limit')
    if not limit:
        return []
    if roots is None:
        roots = DEFAULT_ROOTS
    elif isinstance(roots, (str, os.PathLike)):
        roots = (roots,)
    cache = _cache_path()
    result, seen = [], set()
    for base in roots:
        base = Path(base).expanduser()
        with _LOCK:
            index, groups = _root_index(base, cache, lambda index: index.matching_groups(kind))
        files = index.files
        # Groups are partitioned by type and tag; file and node positions restore traversal order.
        rows = groups[0] if len(groups) == 1 else merge(*groups)
        for file, _, node in rows:
            path = files[file][0]
            if path in seen:
                continue
            if term and term not in node.name_key and term not in node.plugin_key and term not in node.uuid_key:
                continue
            result.append({'file': path, 'nodeId': node.ident, 'name': node.name, 'type': node.type,
                           'plugin': node.plugin, 'enabled': node.enabled})
            if len(result) == limit:
                return result
        seen.update(path for path, _ in files)
    return result
