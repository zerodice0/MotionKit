"""Native parameter paths and frequently omitted Motion channels."""

from math import degrees, isfinite, radians
from typing import NamedTuple
from xml.etree.ElementTree import Element

from .xmlio import MotionError, insert, remove, touch


GROUP = '8589938704'
SCALAR = '8606711824'
EXTENDED = '12901679120'
CATALOG = {}
ORDER = {
    (): '1 2',
    ('1',): '100 103 200 344 230 234 223 243 208 207 216 324 301 304 319 320',
    ('1', '100'): '101 109 105 107 106 102',
    ('1', '200'): '202 203 217 236 241',
    ('1', '208'): '210 211 213 212 214 232',
}


class ChannelSpec(NamedTuple):
    name: str
    flags: str | None
    default: str | None
    group: bool


def _catalog(prefix, rows):
    for row in rows:
        ident, name, *meta = row
        flags, default = meta or (GROUP, None)
        CATALOG[prefix + (str(ident),)] = ChannelSpec(name, flags, default, default is None)


# Modes in the bundled templates; filter-local IDs do not use this catalog.
_catalog((), [(1, 'Properties')])
_catalog(('1',), [(100, 'Transform'), (200, 'Blending'),
                   (208, 'Drop Shadow', '8589971474', None),
                   (207, 'Four Corner', '8589971458', None), (216, 'Crop', '8589971474', None)])
_catalog(('1', '100'), [(101, 'Position'), (109, 'Rotation'), (105, 'Scale'), (107, 'Anchor Point')])
for group in ('101', '109', '105', '107'):
    _catalog(('1', '100', group), [
        (i, axis, EXTENDED if group == '109' or (group in ('101', '107') and i == 3) else SCALAR,
         '1' if group == '105' else '0') for i, axis in enumerate('XYZ', 1)
    ])
_catalog(('1', '100', '109'), [(4, 'Animate', '12901744656', '0')])
_catalog(('1', '200'), [(202, 'Opacity', SCALAR, '1'), (203, 'Blend Mode', '8606777360', '0'),
                           (217, 'Preserve Opacity', EXTENDED, '0')])
_catalog(('1', '216'), [(i, name, EXTENDED, '0') for i, name in enumerate(('Left', 'Right', 'Bottom', 'Top'), 1)])
_catalog(('1', '208'), [(210, 'Color'), (211, 'Opacity', '12884901904', '0.75'),
                           (213, 'Blur', '12884901904', '5'), (212, 'Distance', '12884901904', '5'),
                           (214, 'Angle', '12884901904', '5.497787143782138'),
                           (232, 'Fixed Source', '12884901904', '0')])
_catalog(('1', '208', '210'), [(1, 'Red', SCALAR, '0'), (2, 'Green', SCALAR, '0'),
                                  (3, 'Blue', SCALAR, '0'), (11, 'Color Space', '8590000274', '3')])
_catalog(('1', '207'), list(enumerate(('Bottom Left', 'Bottom Right', 'Top Right', 'Top Left'), 1)))
for corner in '1234':
    _catalog(('1', '207', corner), [(1, 'X', SCALAR, '0'), (2, 'Y', SCALAR, '0')])

_CATALOG_CHILDREN = {}
for _path, _spec in CATALOG.items():
    _CATALOG_CHILDREN.setdefault(_path[:-1], {})[_path[-1]] = _spec

ALIASES = {
    'opacity': ('1/200/202', 'opacity'),
    'blendmode': ('1/200/203', 'enum'),
    'rotation': ('1/100/109/3', 'angle'),
    **{f'crop.{name}': (f'1/216/{i}', None) for i, name in enumerate(('left', 'right', 'bottom', 'top'), 1)},
}
VECTORS = {'position': '1/100/101', 'scale': '1/100/105', 'anchor': '1/100/107'}
for _alias, _group in {**VECTORS, 'rotation': '1/100/109'}.items():
    for _i, _axis in enumerate('xyz', 1):
        ALIASES[f'{_alias}.{_axis}'] = (f'{_group}/{_i}', 'angle' if _alias == 'rotation' else None)


def number(value, label='value', minimum=None, maximum=None):
    if type(value) not in (int, float) or (isinstance(value, float) and not isfinite(value)):
        raise MotionError(f'{label} must be a finite number')
    if minimum is not None and value < minimum or maximum is not None and value > maximum:
        raise MotionError(f'{label} is out of range')
    return value


def integer(value, label, minimum=0, maximum=2**31 - 1):
    if type(value) is not int or not minimum <= value <= maximum:
        raise MotionError(f'{label} must be an integer in [{minimum}, {maximum}]')
    return value


def scalar(value):
    return str(value) if isinstance(value, int) else format(value, '.17g')


def read_value(value):
    if value is None:
        return None
    try:
        return int(value)
    except ValueError:
        try:
            result = float(value)
        except ValueError:
            return value
        return result if isfinite(result) else value


def alias(param):
    if not isinstance(param, str) or not param:
        raise MotionError('param must be a nonempty path')
    key = param.casefold()
    return ALIASES.get(key, (VECTORS.get(key, param), None))


def input_value(value, units):
    if units == 'enum':
        return integer(value, 'blendMode')
    if units == 'opacity':
        return number(value, 'opacity', 0, 1)
    value = number(value)
    return radians(value) if units == 'angle' else value


def output_value(value, units):
    result = read_value(value)
    return degrees(result) if units == 'angle' and isinstance(result, (int, float)) else result


def vector(value, label='value'):
    if not isinstance(value, (list, tuple)) or len(value) not in (2, 3):
        raise MotionError(f'{label} must have two or three axes')
    return value


def channels(elem):
    return elem.findall('parameter') if elem is not None else []


def channel(elem, ident):
    return elem.find(f'parameter[@id="{ident}"]') if elem is not None else None


def new_channel(elem, ident, spec, order, flags=None):
    attrs = {'name': spec[0], 'id': ident, 'flags': flags if flags is not None else spec[1]}
    if spec[2] is not None:
        attrs['default'] = spec[2]
    ranks = {key: i for i, key in enumerate(order)}
    rank = ranks.get(ident, len(ranks))
    index = len(elem)
    for i, child in enumerate(elem):
        if child.tag == 'parameter' and ranks.get(child.get('id'), len(ranks)) > rank:
            index = i
            break
    return insert(elem, index, Element('parameter', attrs))


def has_catalog(owner, node_type):
    return owner.tag in ('scenenode', 'layer', 'group', 'mask') and node_type not in ('project', 'widget', 'rig')


def resolve(owner, param, use_catalog, *, create=False, template=None, load_template=None, version=None):
    path, units = alias(param)
    if not use_catalog and path != param:
        native = owner
        for ident in path.split('/'):
            native = channel(native, ident)
        if native is None or any(c.get('name', '').casefold() == param.casefold() for c in channels(owner)):
            path, units = param, None
    parts = path.removeprefix('./').split('/')
    if not all(parts):
        raise MotionError(f'Invalid parameter path: {param}')
    elem = owner
    ids, names = (), []
    for part in parts:
        found = channels(elem)
        key = part.casefold()
        options = _CATALOG_CHILDREN.get(ids, {}) if use_catalog else {}
        ident = part if part in options else next((i for i, s in options.items() if s.name.casefold() == key), None)
        matches = ([c for c in found if c.get('id') == part] or
                   [c for c in found if c.get('name', '').casefold() == key] or
                   [c for c in found if c.get('id') == ident])
        from_template = False
        if not matches and ident is None:
            if load_template is not None:
                template = load_template(owner)
                load_template = None
            if template is not None:
                candidates = template.match(ids, part)
                if len(candidates) > 1:
                    raise MotionError(f'Ambiguous parameter {param}: IDs {", ".join(candidates)}')
                if candidates:
                    ident = candidates[0]
                    matches = [c for c in found if c.get('id') == ident]
                    from_template = True
            if ident is None:
                available = dict.fromkeys(
                    [c.get('name') for c in found] + [s.name for s in options.values()] +
                    ([s.name for s in template.options(ids).values()] if template is not None else []))
                examples = [name for name in available if name][:5]
                hint = f' (available here: {", ".join(examples)})' if examples else ''
                raise MotionError(f'Unknown parameter: {param}{hint}')
        if len(matches) > 1:
            raise MotionError(f'Ambiguous parameter {param}: IDs {", ".join(c.get("id", "?") for c in matches)}')
        if matches:
            elem = matches[0]
            ident = elem.get('id')
            spec = options.get(ident)
            if spec is None and template is not None:
                spec = template.options(ids).get(ident)
            name = elem.get('name') or ident
        else:
            spec = template.options(ids)[ident] if from_template else options[ident]
            name = spec.name
            if not create:
                elem = None
            elif from_template:
                flags = template.flags(ids, ident, elem, version)
                if flags is None:
                    raise MotionError(f'Conflicting template flags for parameter: {param}')
                elem = new_channel(elem, ident, spec, template.options(ids), flags)
            else:
                elem = new_channel(elem, ident, spec, ORDER.get(ids, '1 2 3 4').split())
        ids += (ident,)
        names.append(name)
    return elem, ids, names, spec, units


def current(elem, spec):
    if elem is None:
        return spec[2] if spec else None
    if elem.get('value') is not None:
        return elem.get('value')
    curve = elem.find('curve')
    if curve is not None and curve.get('value') is not None:
        return curve.get('value')
    if (text := elem.find('text')) is not None:
        return text.text or ''
    if (font := elem.find('font')) is not None:
        return font.text or ''
    return elem.get('default', spec[2] if spec else None)


def writable(elem, spec):
    if channels(elem) or spec and spec.group or elem.find('text') is not None or elem.find('font') is not None:
        raise MotionError('Expected a writable scalar parameter')


def write_scalar(elem, value):
    curves = elem.findall('curve')
    previous = elem.get('value')
    if not curves and previous is not None and read_value(previous) == read_value(value):
        return
    for curve in curves:
        remove(elem, curve)
    touch(elem)
    elem.set('value', value)


def describe(parent, prefix, names, depth, catalog, template=None):
    entries = [(c.get('id'), c) for c in channels(parent)]
    options = _CATALOG_CHILDREN.get(prefix, {}) if catalog else {}
    if template is not None:
        options = options | template.options(prefix)
    existing = {ident for ident, _ in entries}
    entries.extend((ident, None) for ident in options if ident not in existing)
    return [describe_one(elem, prefix + (ident,), names, depth, catalog, template) for ident, elem in entries]


def describe_one(elem, ids, parents, depth, catalog, template=None):
    spec = CATALOG.get(ids) if catalog else None
    if spec is None and template is not None:
        spec = template.options(ids[:-1]).get(ids[-1])
    name = (elem.get('name') or ids[-1]) if elem is not None else spec.name
    names = (*parents, name)
    result = {'path': '/'.join(names), 'ids': '/'.join(ids), 'name': name}
    if channels(elem) or spec and spec.group:
        if depth > 1:
            result['children'] = describe(elem, ids, names, depth - 1, catalog, template)
    elif elem is not None and (keys := elem.findall('curve/keypoint')):
        result['keyframes'] = len(keys)
    elif elem is not None and (elem.get('value') is not None or len(elem)):
        result['value'] = read_value(current(elem, spec))
    else:
        result['default'] = read_value(current(elem, spec))
    return result
