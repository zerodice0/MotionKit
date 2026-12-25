"""Read and edit Apple Motion projects without opening Motion."""

from fractions import Fraction
from pathlib import Path
from xml.etree.ElementTree import Element

from .curves import (MISSING, bool_value, clear_curve, cmtime, edit_curve, fields, get_scalar,
                     key_specs, optional_time, ratio, read_time, timeline_value)
from .graph import Graph, objects, plugin
from .media import import_media
from .params import (VECTORS, describe, describe_one, has_catalog, input_value, integer, number,
                     resolve, scalar, vector, writable, write_scalar)
from .text import edit_style, edit_text, text_value
from .xmlio import Journal, MotionError, Source, insert, put, remove, touch, xml_string


KINDS = {'.motn': 'project', '.moti': 'title', '.moef': 'effect', '.motr': 'transition'}
_OPS = {
    'set': ('node param value', ''),
    'keyframes': ('node param keys', 'replace'),
    'clearKeyframes': ('node param', 'value'),
    'text': ('node text', ''),
    'style': ('node', 'font size color run'),
    'timing': ('node', 'in out offset inFrame outFrame offsetFrame'),
    'rename': ('node name', ''),
    'enable': ('node enabled', ''),
    'duplicate': ('node', 'name'),
    'delete': ('node', 'force'),
    'move': ('node', 'parent index'),
    'copyFrom': ('source node parent', 'index name'),
    'import': ('file parent', 'index name audio'),
    'project': ('', 'width height durationFrames background motionBlur'),
    'publish': ('node param name', ''),
    'unpublish': ('node param', ''),
}


class Document:
    @classmethod
    def load(cls, path) -> 'Document':
        path = Path(path).expanduser().resolve()
        return cls._read(path.read_bytes(), path)

    @classmethod
    def _read(cls, data, path):
        self = cls.__new__(cls)
        self.path = Path(path)
        self.kind = KINDS.get(self.path.suffix.lower())
        if self.kind is None:
            raise MotionError(f'Unsupported Motion extension: {self.path.suffix}')
        self._source = Source(data)
        self._root = self._source.root
        self._bytes = data
        self._graph_cache = None
        self.change = None
        self._bind()
        return self

    def _bind(self):
        self._scene = self._root.find('scene')
        self._settings = self._root.find('scene/sceneSettings')
        if self._settings is None:
            raise MotionError('Motion project has no scene settings')
        try:
            rate = Fraction(self._settings.findtext('frameRate'))
            self._width = int(self._settings.findtext('width'))
            self._height = int(self._settings.findtext('height'))
            self._frames = int(self._settings.findtext('duration'))
        except (TypeError, ValueError, ZeroDivisionError) as exc:
            raise MotionError('Invalid project dimensions, duration, or frame rate') from exc
        if min(rate, self._width, self._height, self._frames) <= 0:
            raise MotionError('Project dimensions, duration, and frame rate must be positive')
        self._fd = 1 / rate
        if self._settings.findtext('NTSC') == '1':
            self._fd *= Fraction(1001, 1000)

    @property
    def _graph(self):
        if self._graph_cache is None:
            self._graph_cache = Graph(self._root, self._scene)
        return self._graph_cache

    def prepare(self):
        """Build the indexes that the first edit needs."""
        self._graph
        self._source.prepare()

    def to_bytes(self) -> bytes:
        if self._bytes is None:
            self._bytes = self._source.render()
        return self._bytes

    def info(self) -> dict:
        published = [dict(target.attrib) for target in self._scene.findall('publishSettings/target')]
        return {'version': self._root.get('version'), 'width': self._width, 'height': self._height,
                'frameRate': float(1 / self._fd), 'frameDuration': ratio(self._fd),
                'durationFrames': self._frames, 'durationSeconds': float(self._fd * self._frames),
                'kind': self.kind, 'published': published, 'nodeCount': sum(map(len, self._graph.ids.values()))}

    def tree(self, depth=None) -> list[dict]:
        if depth is not None:
            integer(depth, 'depth')
        graph = self._graph

        def visit(parent, remaining):
            if remaining == 0:
                return []
            result = []
            for node in objects(parent):
                timing = node.find('timing')
                row = {'id': node.get('id'), 'name': node.get('name', ''), 'type': graph.node_type(node),
                       'enabled': node.findtext('enabled') != '0'}
                row.update({key: optional_time(timing.get(key)) if timing is not None else None
                            for key in ('in', 'out', 'offset')})
                if found := plugin(node):
                    row['plugin'] = found
                if (text := text_value(node)) is not None:
                    row['text'] = text.text or ''
                children = visit(node, None if remaining is None else remaining - 1)
                if children:
                    row['children'] = children
                result.append(row)
            return result

        return visit(self._scene, depth)

    def params(self, node, path=None, depth=2) -> list[dict]:
        owner = self._graph.resolve(node)
        catalog = has_catalog(owner, self._graph.node_type(owner))
        integer(depth, 'depth')
        if depth == 0:
            return []
        defaults = self._template_params(owner)
        if path is None or path == './':
            return describe(owner, (), (), depth, catalog, defaults)
        elem, ids, names, _, _ = resolve(owner, path, catalog, template=defaults)
        children = describe(elem, ids, names, depth, catalog, defaults)
        return children or [describe_one(elem, ids, names[:-1], depth, catalog, defaults)]

    def _template_params(self, node):
        from .donors import parameter_defaults

        factory = self._graph.factory_ids.get(node.get('factoryID'))
        return parameter_defaults(node, factory.get('uuid', '').casefold() if factory is not None else None)

    def _channel(self, node, param, create=False):
        return resolve(node, param, has_catalog(node, self._graph.node_type(node)), create=create,
                       load_template=self._template_params, version=self._root.get('version'))

    def get(self, node, param) -> dict:
        owner = self._graph.resolve(node)
        if self._is_vector(owner, param):
            return self._get_vector(owner, param)
        elem, _, _, spec, units = self._channel(owner, param)
        return get_scalar(elem, spec, units, self._fd)

    def _get_vector(self, owner, param):
        axes, events = {}, {}
        for i, axis in enumerate('xyz'):
            elem, _, _, spec, units = self._channel(owner, f'{param}.{axis}')
            times = []
            row = get_scalar(elem, spec, units, self._fd, times)
            axes[axis] = row
            for time, key in zip(times, row.get('keyframes', ())):
                if time not in events:
                    events[time] = [None, None, None]
                events[time][i] = key
        result = {'explicit': any(row['explicit'] for row in axes.values()), 'axes': axes}
        static = [row.get('value') for row in axes.values()]
        if not events:
            result['value'] = static
            return result
        points = []
        for time in sorted(events):
            event = events[time]
            key = next(key for key in event if key is not None)
            interp = [k['interp'] if k is not None else None for k in event]
            common = all(k is None or k['interp'] == key['interp'] for k in event)
            points.append({**key, 'value': [k['value'] if k is not None else v for k, v in zip(event, static)],
                           'interp': key['interp'] if common else interp})
        result['keyframes'] = points
        return result

    def apply(self, ops, load=None, copy_media=None) -> list[dict]:
        if not isinstance(ops, (list, tuple)):
            raise MotionError('ops must be a list')
        if not ops:
            self.change = None
            return []
        journal = Journal(self._graph)
        results = []
        try:
            with journal:
                for i, op in enumerate(ops):
                    try:
                        kind = op.get('op') if isinstance(op, dict) else None
                        if not isinstance(kind, str) or kind not in _OPS:
                            raise MotionError(f'Unknown op: {kind!r}')
                        required, optional = _OPS[kind]
                        fields(op, ('op', *required.split()), optional.split())
                        results.append(self._apply(kind, op, load, copy_media))
                    except (MotionError, OSError, OverflowError, TypeError) as exc:
                        raise MotionError(f'op {i}: {exc}') from exc
                # IDs freed by an op must not be handed out again within the same list.
                journal.graph._finish()
        except BaseException:
            journal.swap()
            self._bind()
            raise
        if journal.states:
            self._source.changed(journal, remember=True)
            self._bytes = None
        self.change = journal
        return results

    def toggle(self, change, data=None):
        change.swap()
        self._bind()
        self._source.changed(change)
        self._bytes = data

    def _apply(self, kind, op, load, copy_media):
        result = {'op': kind}
        if kind == 'project':
            self._edit_project(op)
            return result
        graph = self._graph
        if kind in ('copyFrom', 'import'):
            parent = self._scene if op['parent'] is None else graph.resolve(op['parent'])
            if 'index' in op:
                integer(op['index'], 'index')
            if kind == 'import':
                if copy_media is None:
                    raise MotionError('Import requires a document file transaction')
                return {**result, **import_media(graph, parent, op, copy_media, self._fd, self._frames)}
            donor = (Document.load if load is None else load)(op['source'])
            result['id'] = graph.clone(donor._graph.resolve(op['node']), parent, op.get('index'), op.get('name'),
                                       source=donor._graph, destination=self.path)
            return result
        node = graph.resolve(op['node'])
        result['id'] = node.get('id')
        if kind in ('set', 'keyframes', 'clearKeyframes'):
            self._edit_param(kind, node, op)
        elif kind == 'text':
            edit_text(node, op['text'], graph)
        elif kind == 'style':
            edit_style(node, op, graph)
        elif kind == 'timing':
            for elem in (node, *(t for t in graph.linked_tracks(node) if node.find('linkedobjects') is not None)):
                self._edit_timing(elem, op)
        elif kind == 'rename':
            graph.rename(node, op['name'])
        elif kind == 'enable':
            self._enable(node, bool_value(op['enabled'], 'enabled'))
        elif kind == 'duplicate':
            if 'name' in op:
                xml_string(op['name'], 'name')
            result['id'] = graph.duplicate(node, op.get('name'))
        elif kind == 'delete':
            graph.delete(node, bool_value(op.get('force', False), 'force'))
        elif kind == 'move':
            if 'parent' not in op:
                parent = graph.parents[node]
            else:
                parent = self._scene if op['parent'] is None else graph.resolve(op['parent'])
            if 'index' in op:
                integer(op['index'], 'index')
            graph.move(node, parent, op.get('index'))
        else:
            self._publication(kind, node, op)
        return result

    def _is_vector(self, node, param):
        return (isinstance(param, str) and param.casefold() in VECTORS
                and has_catalog(node, self._graph.node_type(node)))

    def _edit_param(self, kind, node, op):
        param = op['param']
        is_vector = self._is_vector(node, param)
        if kind == 'keyframes':
            replace = bool_value(op.get('replace', True), 'replace')
            keys = key_specs(op['keys'], self._fd)
            if is_vector:
                count = len(vector(next(iter(keys.values()))[0], 'key value'))
                if any(len(vector(value, 'key value')) != count for value, *_ in keys.values()):
                    raise MotionError('Vector keyframes must have the same number of axes')
                for index, axis in enumerate('xyz'[:count]):
                    elem, _, _, spec, units = self._channel(node, f'{param}.{axis}', create=True)
                    edit_curve(elem, spec, units, {t: (v[index], *rest) for t, (v, *rest) in keys.items()}, replace, self._fd)
            else:
                elem, _, _, spec, units = self._channel(node, param, create=True)
                edit_curve(elem, spec, units, keys, replace, self._fd)
            return
        value = op.get('value', MISSING)
        if is_vector:
            values = [MISSING] * 3 if value is MISSING else vector(value)
            entries = zip((f'{param}.{axis}' for axis in 'xyz'), values)
        else:
            entries = ((param, value),)
        for path, item in entries:
            elem, _, _, spec, units = self._channel(node, path, create=item is not MISSING)
            if elem is None:
                continue
            if kind == 'set':
                writable(elem, spec)
                write_scalar(elem, scalar(input_value(item, units)))
            else:
                clear_curve(elem, spec, units, item)

    def _edit_timing(self, node, op):
        timing = node.find('timing')
        values = {}
        for key in ('in', 'out', 'offset'):
            frame = key + 'Frame'
            if key in op or frame in op:
                values[key] = cmtime(timeline_value(op, key, frame, self._fd))
        if not values:
            raise MotionError('Provide in, out, or offset')
        if timing is None:
            index = next((i for i, c in enumerate(node) if c.tag in ('foldFlags', 'baseFlags', 'parameter')), len(node))
            timing = insert(node, index, Element('timing', {'in': '0 1 1 0', 'out': cmtime((self._frames - 1) * self._fd),
                                                            'offset': '0 1 1 0'}))
        touch(timing)
        timing.attrib.update(values)

    @staticmethod
    def _enable(node, enabled):
        matches = node.findall('enabled')
        if enabled:
            for elem in matches:
                remove(node, elem)
        elif not matches:
            base = node.find('baseFlags')
            if base is None:
                raise MotionError('Node has no baseFlags for its enabled state')
            elem = Element('enabled')
            elem.text = '0'
            insert(node, list(node).index(base) + 1, elem)
        else:
            touch(matches[0])
            matches[0].text = '0'

    def _edit_project(self, op):
        if len(op) == 1:
            raise MotionError('Provide width, height, durationFrames, background, or motionBlur')
        for key in ('width', 'height'):
            if key in op:
                value = integer(op[key], key, 1)
                put(self._settings, key, value)
                setattr(self, '_' + key, value)
        if 'background' in op:
            color = op['background']
            if not isinstance(color, (list, tuple)) or len(color) not in (3, 4):
                raise MotionError('background must have three or four channels')
            item = self._settings.find('backgroundColor')
            if item is None:
                item = insert(self._settings, len(self._settings), Element('backgroundColor'))
            touch(item)
            for key, value in zip(('red', 'green', 'blue', 'alpha'), color):
                item.set(key, scalar(number(value, 'background', 0, 1)))
            if 'alpha' not in item.attrib:
                item.set('alpha', '1')
        if 'motionBlur' in op:
            self._edit_motion_blur(op['motionBlur'])
        if 'durationFrames' in op:
            frames = integer(op['durationFrames'], 'durationFrames', 1)
            if frames != self._frames:
                self._resize_project(frames)

    def _edit_motion_blur(self, blur):
        if isinstance(blur, dict):
            fields(blur, (), ('samples', 'shutterAngle'))
            if 'samples' in blur:
                put(self._settings, 'motionBlurSamples', integer(blur['samples'], 'samples', 1, 256))
            if 'shutterAngle' in blur:
                angle = number(blur['shutterAngle'], 'shutterAngle', 1, 360)
                put(self._settings, 'motionBlurDuration', scalar(angle / 360))
            blur = True
        enabled = bool_value(blur, 'motionBlur')
        # Exports and Final Cut Pro follow the mode, Motion's canvas follows the viewer flag.
        export = self._scene.find('exportSettings')
        if export is None:
            export = insert(self._scene, len(self._scene), Element('exportSettings'))
        put(export, 'motionBlurMode', 0 if enabled else 1)
        viewer = self._root.find('viewer[@subview="0"]')
        if viewer is None:
            viewer = insert(self._root, len(self._root), Element('viewer', subview='0'))
        put(viewer, 'showMotionBlur', int(enabled))

    def _resize_project(self, frames):
        old_length, new_length = self._frames * self._fd, frames * self._fd
        old_end, new_end = old_length - self._fd, new_length - self._fd
        put(self._settings, 'duration', frames)
        for tag in ('timeRange', 'playRange'):
            target = self._scene.find(tag)
            if target is None:
                index = next((i for i, c in enumerate(self._scene) if c.tag in ('flags', 'scenenode', 'layer')), len(self._scene))
                target = insert(self._scene, index, Element(tag, {'offset': '0 1 1 0', 'duration': cmtime(old_length)}))
            start, length = read_time(target.get('offset')), read_time(target.get('duration'))
            if tag == 'timeRange' or start == 0 and length == old_length:
                touch(target)
                target.set('duration', cmtime(new_length))
            elif start + length > new_length:
                start = min(start, new_end)
                touch(target)
                target.set('offset', cmtime(start))
                target.set('duration', cmtime(new_length - start))
        current = self._scene.find('currentFrame')
        if current is not None and read_time(current.text) > new_end:
            touch(current)
            current.text = cmtime(new_end)
        for timing in self._scene.iter('timing'):
            try:
                full_span = (read_time(timing.get('in')) == 0 and read_time(timing.get('offset')) == 0
                             and read_time(timing.get('out')) == old_end)
            except MotionError:
                continue
            if full_span:
                touch(timing)
                timing.set('out', cmtime(new_end))
        self._frames = frames

    def _publication(self, kind, node, op):
        _, ids, _, _, _ = self._channel(node, op['param'], create=kind == 'publish')
        path = './' + '/'.join(ids)
        ident = node.get('id')
        settings = self._scene.find('publishSettings')
        if kind == 'publish':
            name = xml_string(op['name'], 'name')
            if settings is None:
                settings = insert(self._scene, list(self._scene).index(self._settings) + 1, Element('publishSettings'))
                put(settings, 'version', 2)
            target = next((t for t in settings.findall('target') if t.get('object') == ident
                           and t.get('channel', '').removeprefix('./') == path[2:]), None)
            if target is None:
                insert(settings, len(settings), Element('target', {'object': ident, 'channel': path, 'name': name}))
            else:
                touch(target)
                target.set('name', name)
        elif settings is not None:
            for target in settings.findall('target'):
                if target.get('object') == ident and target.get('channel', '').removeprefix('./') == path[2:]:
                    remove(settings, target)
