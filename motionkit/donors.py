"""Find reusable nodes in installed Motion templates."""

import os
from pathlib import Path
from xml.etree import ElementTree as ET

from .document import KINDS
from .graph import FACTORY_TYPES, NODE_TAGS, plugin
from .params import integer
from .xmlio import MotionError


DEFAULT_ROOTS = (
    Path('/Applications/Final Cut Pro.app/Contents/PlugIns/MediaProviders/MotionEffect.fxp/Contents/Resources'),
    Path('/Applications/Motion.app/Contents/Resources'),
)


def _templates(roots):
    seen = set()
    for base in roots:
        base = Path(base).expanduser()
        if base.is_file():
            paths = (base,)
        else:
            def walk():
                for directory, folders, files in os.walk(base):
                    folders.sort()
                    for name in sorted(files):
                        yield Path(directory) / name

            paths = walk()
        for path in paths:
            if path.suffix.lower() in KINDS and (path := path.resolve()) not in seen:
                seen.add(path)
                yield path


def find_donors(kind, name=None, roots=None, limit=50) -> list[dict]:
    if not isinstance(kind, str) or not kind.strip():
        raise MotionError('kind must name a Motion node type')
    kind = kind.strip().casefold().replace(' ', '')
    types = {value.casefold() for value in (*NODE_TAGS, *FACTORY_TYPES.values())}
    aliases = {value + 's': value for value in types}
    aliases.update({'linkbehavior': 'link', 'rigbehaviors': 'rigbehavior'})
    kind = aliases.get(kind, kind)
    if kind not in types:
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
    result = []
    for path in _templates(roots):
        try:
            root = ET.parse(path).getroot()
        except (ET.ParseError, OSError):
            continue
        if root.tag != 'ozml':
            continue
        factories = {factory.get('id'): factory.get('uuid', '').casefold() for factory in root.findall('factory')}
        for node in root.iter():
            ident = node.get('id')
            if node.tag not in NODE_TAGS or ident is None:
                continue
            fallback = 'generator' if node.tag == 'scenenode' and node.get('pluginUUID') else node.tag
            node_type = FACTORY_TYPES.get(factories.get(node.get('factoryID')), fallback)
            if kind not in (node_type.casefold(), node.tag.casefold()):
                continue
            label, effect = node.get('name', ''), plugin(node)
            if term and not any(term in value.casefold() for value in (label, effect or '', node.get('pluginUUID', ''))):
                continue
            result.append({'file': str(path), 'nodeId': ident, 'name': label, 'type': node_type, 'plugin': effect,
                           'enabled': node.findtext('enabled') != '0'})
            if len(result) == limit:
                return result
    return result
