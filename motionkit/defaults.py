"""Discover omitted channels from observed Motion template metadata."""

from collections import defaultdict
from graphlib import CycleError, TopologicalSorter

from .graph import FACTORY_TYPES, _DYNAMIC_ATTRS, _PARAM_REFS, _numeric, _parameter_ref
from .params import ChannelSpec, channels


_TEMPLATE_TYPES = {'generator', 'emitter', 'particleCell', 'replicator', 'replicatorCell', 'camera', 'light'}
# Flag bits that vary between otherwise identical channels of the installed templates, with or without a value.
_VARYING_FLAGS = 1 | 1 << 24 | 1 << 32


def identity(node, factory_uuid):
    uuid = node.get('pluginUUID') or factory_uuid
    if not uuid or (node.tag not in {'filter', 'behavior'} and not (
            node.tag == 'scenenode' and (node.get('pluginUUID') or FACTORY_TYPES.get(uuid) in _TEMPLATE_TYPES))):
        return None
    return uuid.casefold(), node.get('pluginVersion')


def collect_channels(node, kind, known_ids, factories, published):
    dynamic = node.find('dynamicChannelIDSet')
    dynamic_ids = {dynamic.get(attr) for attr in _DYNAMIC_ATTRS} if dynamic is not None else ()

    def visit(parent, prefix=(), in_publication=False):
        rows = []
        for parameter in channels(parent):
            ident, name, flags = (parameter.get(attr) for attr in ('id', 'name', 'flags'))
            if not _numeric(ident) or ident in dynamic_ids or not name or not _numeric(flags):
                continue
            key = name.casefold()
            if (key in _PARAM_REFS or key == 'media' and ident == '104'
                    or parent is node and node.tag == 'behavior' and (
                        key in {'widget', 'object'} or kind == 'link' and ident in {'199', '201'}
                        or kind == 'rigBehavior' and ident in {'199', '200'})
                    or _parameter_ref(parameter, parent, known_ids, factories)):
                continue
            path = (*prefix, ident)
            exposed = in_publication or path in published
            if path == ('2', '1') and node.tag == 'scenenode' and name == node.get('name'):
                name = node.get('pluginName') or name
            if sub := visit(parameter, path, exposed):
                rows.append((ident, name, flags, None, exposed, tuple(sub)))
            else:
                default = parameter.get('default')
                curve = parameter.find('curve[@type="1"]')
                if default is None and curve is not None:
                    default = curve.get('default')
                if default is not None and all(child.tag in {'curve', 'foldFlags', 'rangeName'} for child in parameter):
                    animated = curve is not None and curve.find('keypoint') is not None
                    rows.append((ident, name, flags, default, exposed or animated, ()))
        return rows

    return tuple(visit(node))


def _order(sequences):
    # Omission gives partial orders; using the first observed list would lose later anchors.
    graph = TopologicalSorter()
    for sequence in sequences:
        previous = ()
        for ident in sequence:
            graph.add(ident, *previous)
            previous = (ident,)
    try:
        return tuple(graph.static_order())
    except CycleError:
        return tuple(dict.fromkeys(ident for seq in sorted(sequences, key=len, reverse=True) for ident in seq))


class _Group:
    def __init__(self, samples):
        names, defaults, shapes = defaultdict(dict), defaultdict(set), defaultdict(set)
        self.samples = []
        for version, parent_flags, rows in samples:
            flags = {}
            for ident, name, value, default, edited, children in rows:
                names[ident][name] = None
                defaults[ident].add(default)
                shapes[ident].add(children)
                flags[ident] = (value, edited)
            self.samples.append((version, parent_flags, flags))
        self.options = {}
        aliases = defaultdict(list)
        sequences = list(dict.fromkeys(tuple(flags) for _, _, flags in self.samples))
        for ident in _order(sequences):
            if len(shapes[ident]) != 1:
                continue
            values = defaults[ident]
            self.options[ident] = ChannelSpec(next(iter(names[ident])), None,
                                              next(iter(values)) if len(values) == 1 else None,
                                              next(iter(shapes[ident])))
            for name in {name.casefold() for name in names[ident]}:
                aliases[name].append(ident)
        self.aliases = dict(aliases)


class TemplateParams:
    def __init__(self, samples):
        groups = defaultdict(dict)

        def visit(prefix, version, parent_flags, rows):
            # Group metadata only needs the presence of subgroups, not their nested content.
            signature = tuple((i, name, flags, default, edited, bool(children))
                              for i, name, flags, default, edited, children in rows)
            groups[prefix][version, parent_flags, signature] = None
            for ident, _, flags, _, _, children in rows:
                if children:
                    visit((*prefix, ident), version, flags, children)

        for version, rows in samples:
            visit((), version, None, rows)
        self.groups = {prefix: _Group(group) for prefix, group in groups.items()}

    def options(self, prefix):
        group = self.groups.get(prefix)
        return group.options if group is not None else {}

    def match(self, prefix, part):
        group = self.groups.get(prefix)
        if group is None:
            return ()
        return (part,) if part in group.options else group.aliases.get(part.casefold(), ())

    def flags(self, prefix, ident, parent, version):
        samples = [(v, p, f) for v, p, f in self.groups[prefix].samples if ident in f]
        values = {f[ident][0] for _, _, f in samples}
        if len(values) == 1:
            return next(iter(values))
        parent_flags = parent.get('flags')
        siblings = {p.get('id'): p.get('flags') for p in channels(parent)}
        major = version.partition('.')[0] if version else None
        # Match observed storage context, not the most common flags in unrelated templates.
        def score(sample):
            v, p, flags = sample
            shared = siblings.keys() & flags.keys()
            matches = sum(siblings[i] == flags[i][0] for i in shared)
            return (v.partition('.')[0] == major, matches, matches - len(shared),
                    parent_flags is not None and p == parent_flags, v == version, not flags[ident][1])

        best = max(map(score, samples))
        values = {row[2][ident][0] for row in samples if score(row) == best}
        if len({int(value) & ~_VARYING_FLAGS for value in values}) != 1:
            return None
        return min(values, key=int)
