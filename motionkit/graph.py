"""Index the Motion object graph and remap donor references."""

import copy
import re
from collections import defaultdict
from heapq import heappop, heappush
from pathlib import Path
from urllib.parse import unquote, urlsplit
from xml.etree.ElementTree import Element

from .params import integer
from .xmlio import MotionError, insert, remove, touch, xml_string

_IMAGE_FACTORY = '66fc0d6af6a911d6a7a7000393670732'
_OUTPUT_FACTORY = '6b337e9c21aa11d7a08700039375d2ba'
_MIN_OBJECT_ID = 10000


NODE_TAGS = frozenset('scenenode layer group footage clip audio audioTrack mask filter behavior'.split())
_ID_TAGS = NODE_TAGS | {'style', 'paragraphStyle', 'material', 'dynamicParameter'}
FACTORY_TYPES = {
    '7d468273c013498e9806a0d7bc32fddf': 'project',
    'babfc7777f4711d7aaa7000393833f6a': 'text',
    '712462a4323911d78f8400039389b702': 'shape',
    _IMAGE_FACTORY: 'image',
    '65cb4dc9d4504fa281921f5f751fba06': 'widget',
    'e35c74f01d5042f6b468eb530169bfb7': 'widget',
    '402246385249454b90e08b2ee1b6bf06': 'rig',
    'dd0036f96c9e4bfdadb82f71fbf5c9d8': 'rigBehavior',
    '68fba2c1aa094655bf4b81587efec626': 'link',
    '615c4bf6406511d88802000a95af90f2': 'generator',
    '036c5baf38d311d9979d000a95af90f2': 'generator',
    'bee744aa45d511d89801000a95af90f2': 'generator',
    '84414060b0fd11d99bb5000a957d5fce': 'clone',
    'eb05a238b3c511d7a70f00039366fb58': 'emitter',
    '8b8df2b5b33d11d7ab8900039366fb58': 'particleCell',
    'caf198bdb7c34dccb8af6ebb4f382ae3': 'replicator',
    'dab733bb21ab47e08874d786d2fdddc9': 'replicatorCell',
    '43c1dc5a125c11d9a1d4000a95b0025a': 'replicator',
    'd14bf2ee2e9411d99824000a95b0025a': 'replicatorCell',
    'de1a9415beb34e5fb0964d1528bef14a': 'camera',
    'c8607b294c0446cea658e7c290b295f5': 'light',
}

_CONTAINERS = {
    'scene': {'layer', 'group', 'scenenode', 'footage', 'audio'},
    'layer': {'layer', 'group', 'scenenode', 'filter', 'behavior', 'mask'},
    'group': {'layer', 'group', 'scenenode', 'filter', 'behavior', 'mask'},
    'scenenode': {'scenenode', 'filter', 'behavior', 'mask'},
    'mask': {'scenenode', 'filter', 'behavior'},
    'footage': {'clip', 'scenenode'},
    'audio': {'audioTrack', 'scenenode'},
}
_EFFECT = {'filter', 'behavior'}
_REF_ATTRIBUTES = {'affecting': ('object',), 'host': ('hostID',), 'styleRun': ('style',),
                   'target': ('object',), 'collapseState': ('id',)}
_REF_TEXT = {'linkedobjects', 'currentObject', 'activeLayer'}
_UI_REFS = {'currentObject', 'activeLayer', 'collapseState'}
_PARAM_REFS = {
    'affecting object (hidden)', 'source object', 'source media', 'mask source', 'particle source',
    'object source', 'map image', 'height map', 'source image', 'blur map', 'image source', 'brush source',
}
_REF_OR_SELECTOR = {'source', 'image', 'target', 'shape source', 'texture', 'mask', 'depth map'}
_DYNAMIC_ATTRS = ('offsetChannelID', 'rangeMinChannelID', 'rangeMaxChannelID')
_CHANNEL_REF_TEXT = {'sourceParentChannelRef', 'sourceChannelRef', 'offsetChannelRef', 'minChannelRef', 'maxChannelRef'}
_META_BEFORE_EFFECTS = {'aspectRatio', 'flags', 'timing', 'foldFlags', 'baseFlags', 'parameter'}


def objects(parent):
    return (e for e in parent if e.tag in NODE_TAGS and e.get('id') is not None)


def plugin(elem):
    return elem.get('pluginName') or elem.get('pluginUUID')


def _numeric(value):
    return isinstance(value, str) and value.isascii() and value.isdecimal()


def _ref_flags(elem):
    raw = elem.get('flags') or elem.findtext('flags')
    return _numeric(raw) and int(raw) & (1 << 36)


def _media_ref(elem, parent):
    return elem.get('id') == '300' and parent is not None and parent.tag == 'parameter' and parent.get('id') == '324'


def _ref_candidate(elem, parent):
    if elem.tag in _REF_ATTRIBUTES or elem.tag in _REF_TEXT:
        return True
    if elem.tag != 'parameter':
        return False
    name, ident = elem.get('name', '').casefold(), elem.get('id')
    return (name in _PARAM_REFS or name in _REF_OR_SELECTOR or name == 'media' and ident == '104'
            or _media_ref(elem, parent)
            or parent is not None and parent.tag == 'behavior' and (name in {'widget', 'object'}
                                                                    or ident in {'199', '200', '201'})
            or _ref_flags(elem))


def _parameter_ref(elem, parent, known, factories):
    value = elem.get('value')
    if not _numeric(value) or value == '0':
        return False
    name = elem.get('name', '').casefold()
    ident = elem.get('id')
    if parent is not None and parent.tag == 'behavior':
        factory = factories.get(parent.get('factoryID'))
        kind = FACTORY_TYPES.get(factory.get('uuid', '').casefold()) if factory is not None else None
        if kind == 'link' and ident in {'199', '201'} or kind == 'rigBehavior' and ident in {'199', '200'}:
            return True
    if name in _PARAM_REFS or parent is not None and parent.tag == 'behavior' and name in {'widget', 'object'}:
        return True
    if name == 'media' and ident == '104' or _media_ref(elem, parent):
        return True
    # FxPlug uses the high bit on some numeric controls as well as references.
    return (name in _REF_OR_SELECTOR and value in known
            or len(value) >= 4 and _ref_flags(elem) and (name in _REF_OR_SELECTOR or value in known))


def _references(parent, elem, known, factories):
    for attr in _REF_ATTRIBUTES.get(elem.tag, ()):
        value = elem.get(attr)
        if _numeric(value) and value != '0':
            yield parent, elem, attr, (value,)
    if elem.tag in _REF_TEXT:
        values = tuple(x for x in re.findall(r'\d+', elem.text or '') if x != '0')
        if values:
            yield parent, elem, None, values
    elif elem.tag == 'parameter' and _parameter_ref(elem, parent, known, factories):
        yield parent, elem, 'value', (elem.get('value'),)


def references(root, known, factories):
    stack = [(None, root)]
    while stack:
        parent, elem = stack.pop()
        stack.extend((elem, child) for child in reversed(elem))
        yield from _references(parent, elem, known, factories)


def media_urls(root):
    for elem in root.iter():
        if elem.tag in {'relativeURL', 'pathURL', 'absoluteURL'} and elem.text:
            url = urlsplit(elem.text)
            if url.scheme not in ('', 'file') or url.netloc not in ('', 'localhost'):
                raise MotionError(f'Unsupported media URL: {elem.text}')
            yield Path(unquote(url.path)).expanduser()


def _strip_layout(elem):
    for sub in elem.iter():
        if not len(sub):
            continue
        pieces = (sub.text, *(child.tail for child in sub))
        if all(piece is None or piece.isspace() for piece in pieces) and any(
                piece and '\n' in piece for piece in pieces):
            sub.text = None
            for child in sub:
                child.tail = None


class Graph:
    def __init__(self, root, scene):
        self.root = root
        self.scene = scene
        self.parents = {}
        self.ids = defaultdict(set)
        self.names = defaultdict(set)
        self.factory_ids = {f.get('id'): f for f in root.findall('factory')}
        self.factory_uuids = {f.get('uuid', '').casefold(): f for f in self.factory_ids.values()}
        self.next_factory = max((int(i) for i in self.factory_ids if _numeric(i)), default=0) + 1
        self.next_id = _MIN_OBJECT_ID
        self._counts = {}
        self._heap = []
        self._heap_ids = set()
        self._ref_elements = set()
        self._register(root, None)

    @staticmethod
    def _drop(index, key, elem):
        matches = index[key]
        matches.remove(elem)
        if not matches:
            del index[key]

    def _count(self, value, delta):
        if not _numeric(value):
            return
        ident = int(value)
        count = self._counts.get(ident, 0) + delta
        if count:
            self._counts[ident] = count
            if ident not in self._heap_ids:
                heappush(self._heap, -ident)
                self._heap_ids.add(ident)
            self.next_id = max(self.next_id, ident + 1)
        else:
            del self._counts[ident]

    def _finish(self):
        while self._heap and -self._heap[0] not in self._counts:
            self._heap_ids.remove(-heappop(self._heap))
        self.next_id = max(_MIN_OBJECT_ID, 1 - self._heap[0]) if self._heap else _MIN_OBJECT_ID

    def _register(self, root, parent):
        if parent is self.root and root.tag == 'factory':
            ident = root.get('id')
            self.factory_ids[ident] = self.factory_uuids[root.get('uuid', '').casefold()] = root
            if _numeric(ident):
                self.next_factory = max(self.next_factory, int(ident) + 1)
        stack = [(parent, root)]
        while stack:
            owner, elem = stack.pop()
            self.parents[elem] = owner
            ident = elem.get('id')
            if elem.tag in NODE_TAGS and ident is not None:
                self.ids[ident].add(elem)
                self.names[elem.get('name', '')].add(elem)
            if elem.tag != 'factory':
                self._count(ident, 1)
            if elem.tag == 'dynamicChannelIDSet':
                for attr in _DYNAMIC_ATTRS:
                    self._count(elem.get(attr), 1)
            if _ref_candidate(elem, owner):
                self._ref_elements.add(elem)
            stack.extend((elem, child) for child in reversed(elem))

    def _unregister(self, root):
        for elem in root.iter():
            if elem not in self.parents:
                continue
            owner = self.parents.pop(elem)
            ident = elem.get('id')
            if elem.tag in NODE_TAGS and ident is not None:
                self._drop(self.ids, ident, elem)
                self._drop(self.names, elem.get('name', ''), elem)
            if elem.tag != 'factory':
                self._count(ident, -1)
            elif owner is self.root:
                del self.factory_ids[ident]
                del self.factory_uuids[elem.get('uuid', '').casefold()]
                if _numeric(ident) and int(ident) + 1 == self.next_factory:
                    self.next_factory = max((int(i) for i in self.factory_ids if _numeric(i)), default=0) + 1
            if elem.tag == 'dynamicChannelIDSet':
                for attr in _DYNAMIC_ATTRS:
                    self._count(elem.get(attr), -1)
            self._ref_elements.discard(elem)

    def node_type(self, elem):
        factory = self.factory_ids.get(elem.get('factoryID'))
        uuid = factory.get('uuid', '').casefold() if factory is not None else ''
        fallback = 'generator' if elem.tag == 'scenenode' and elem.get('pluginUUID') else elem.tag
        return FACTORY_TYPES.get(uuid, fallback)

    def resolve(self, selector):
        if type(selector) is int:
            selector = str(selector)
        if not isinstance(selector, str) or not selector:
            raise MotionError('node must be an ID, name, or name path')
        matches = self.ids.get(selector)
        if not matches and '/' in selector:
            parts = selector.removeprefix('/').split('/')
            resolved = set()
            for candidate in self.names.get(parts[-1], ()):
                elem = candidate
                for part in reversed(parts):
                    if elem is None or elem.get('name') != part:
                        break
                    elem = self.parents[elem]
                else:
                    if elem is self.scene or elem is not None and not selector.startswith('/'):
                        resolved.add(candidate)
            matches = resolved
        if not matches:
            matches = self.names.get(selector)
        if not matches:
            raise MotionError(f'Unknown node: {selector}')
        if len(matches) > 1:
            # Motion gives a layer and its sound the name of their source clip.
            matches = {e for e in matches if e.tag not in ('clip', 'audioTrack')} or matches
        if len(matches) > 1:
            ids = sorted(e.get('id') for e in matches)
            raise MotionError(f'Ambiguous node {selector}: candidate IDs {", ".join(ids)}')
        return next(iter(matches))

    def _rename_index(self, elem, name):
        old = elem.get('name', '')
        if old != name and elem.tag in NODE_TAGS and elem.get('id') is not None:
            self._drop(self.names, old, elem)
            self.names[name].add(elem)

    def rename(self, elem, name):
        xml_string(name, 'name')
        touch(elem)
        self._rename_index(elem, name)
        elem.set('name', name)

    def _slot(self, parent, elem, index, excluding=None):
        if elem.tag not in _CONTAINERS.get(parent.tag, ()):
            raise MotionError(f'Cannot place {elem.tag} in {parent.tag}')
        effects = elem.tag in _EFFECT
        remaining = [c for c in parent if c is not excluding]
        peers = [i for i, c in enumerate(remaining) if c.tag in NODE_TAGS and (c.tag in _EFFECT) == effects]
        ordinal = len(peers) if index is None else integer(index, 'index', 0, len(peers))
        if ordinal < len(peers):
            return peers[ordinal]
        if peers:
            return peers[-1] + 1
        if effects or parent is self.scene:
            return len(remaining)
        return next((i for i, c in enumerate(remaining) if c.tag in _META_BEFORE_EFFECTS), len(remaining))

    def _movable(self, elem):
        if self.node_type(elem) == 'project':
            raise MotionError('The project object cannot be moved, copied, or deleted')

    def move(self, elem, parent, index):
        self._movable(elem)
        old = self.parents[elem]
        ancestor = parent
        while ancestor is not None:
            if ancestor is elem:
                raise MotionError('Cannot move a node into its own subtree')
            ancestor = self.parents.get(ancestor)
        new = self._slot(parent, elem, index, elem if old is parent else None)
        if old is parent and old[new] is elem:
            return
        remove(old, elem, moving=True)
        insert(parent, new, elem, moving=True)

    def _new_id(self):
        if self.next_id >= 2**32 - 1:
            raise MotionError('No native object IDs remain')
        ident = str(self.next_id)
        self.next_id += 1
        return ident

    def _add_factory(self, factory):
        ident = str(self.next_factory)
        factory.set('id', ident)
        index = next((len(self.root) - i for i, e in enumerate(reversed(self.root)) if e.tag == 'factory'), None)
        if index is None:
            index = next((i for i, e in enumerate(self.root) if e.tag != 'displayversion'), len(self.root))
        insert(self.root, index, factory)
        return ident

    def _factory(self, source, ident):
        origin = source.factory_ids.get(ident)
        if origin is None or not origin.get('uuid'):
            raise MotionError(f'Missing donor factory {ident}')
        uuid = origin.get('uuid').casefold()
        factory = self.factory_uuids.get(uuid)
        if factory is None:
            factory = copy.deepcopy(origin)
            _strip_layout(factory)
            return self._add_factory(factory)
        return factory.get('id')

    def clone(self, elem, parent, index, name, source=None, destination=None):
        duplicate = source is None
        source = self if duplicate else source
        source._movable(elem)
        if name is not None:
            xml_string(name, 'name')
        if not duplicate:
            for media in media_urls(elem):
                candidate = media if media.is_absolute() else destination.parent / media
                if not candidate.is_file():
                    raise MotionError(f'Donor media is unavailable: {media}')
        clone = copy.deepcopy(elem)
        # The copy must not claim the sound of the original; `duplicate` gives it one of its own.
        for sub in list(clone.iter()):
            if (link := sub.find('linkedobjects')) is not None:
                sub.remove(link)
        remap, dynamic = {}, {}
        for sub in clone.iter():
            ident = sub.get('id')
            if sub.tag in _ID_TAGS and ident is not None:
                if ident in remap:
                    raise MotionError(f'Donor subtree has duplicate ID {ident}')
                remap[ident] = self._new_id()
                sub.set('id', remap[ident])
            if sub.tag == 'dynamicChannelIDSet':
                for attr in _DYNAMIC_ATTRS:
                    if (value := sub.get(attr)) and value != '0':
                        if value not in dynamic:
                            dynamic[value] = self._new_id()
                        sub.set(attr, dynamic[value])
        for _, sub, attr, values in references(clone, source.ids.keys() | remap.keys(), source.factory_ids):
            if not duplicate and set(values) - remap.keys():
                outside = sorted(set(values) - remap.keys())
                raise MotionError(f'Donor references outside its subtree: {", ".join(outside)}')
            if attr is None:
                sub.text = re.sub(r'\d+', lambda m: remap.get(m[0], m[0]), sub.text)
            else:
                value = values[0]
                sub.set(attr, remap.get(value, value))
                if sub.tag == 'target' and sub.get('channel') == value:
                    sub.set('channel', remap.get(value, value))
        merged = {}
        channel_ids = {**dynamic}
        channel_ids.update({p.get('id'): remap[p.get('id')] for p in elem.iter('paragraphStyle') if p.get('id') in remap})
        for sub in clone.iter():
            if sub.tag == 'parameter' and (ident := sub.get('id')) in channel_ids:
                sub.set('id', channel_ids[ident])
            if not duplicate and _numeric(ident := sub.get('factoryID')) and ident != '0':
                if ident not in merged:
                    merged[ident] = self._factory(source, ident)
                sub.set('factoryID', merged[ident])
            for attr in ('channel', 'affectingChannel'):
                value = sub.get(attr, '')
                if value.startswith('./') and dynamic:
                    sub.set(attr, '/'.join(dynamic.get(part, part) for part in value.split('/')))
            if sub.tag in _CHANNEL_REF_TEXT and sub.text and sub.text.startswith('./') and dynamic:
                sub.text = '/'.join(dynamic.get(part, part) for part in sub.text.split('/'))
        if name is not None:
            clone.set('name', name)
        _strip_layout(clone)
        if duplicate:
            siblings = [c for c in parent if c.tag in NODE_TAGS and (c.tag in _EFFECT) == (elem.tag in _EFFECT)]
            index = siblings.index(elem) + 1
        insert(parent, self._slot(parent, clone, index), clone)
        return clone.get('id')

    def duplicate(self, elem, name):
        ident = self.clone(elem, self.parents[elem], None, name)
        copied = next(e for e in self.ids[ident] if e.tag == elem.tag)
        pairs = zip([e for e in elem.iter() if e.tag in NODE_TAGS], [e for e in copied.iter() if e.tag in NODE_TAGS])
        for old, new in list(pairs):
            if old.find('linkedobjects') is None:
                continue
            for track in self.linked_tracks(old):
                sound = self.clone(track, self.parents[track], None, new.get('name'))
                new_track = next(e for e in self.ids[sound] if e.tag == 'audioTrack')
                for node, target in ((new, sound), (new_track, new.get('id'))):
                    link = Element('linkedobjects')
                    link.text = target
                    index = next((i for i, c in enumerate(node) if c.tag in ('timing', 'foldFlags', 'baseFlags', 'parameter')),
                                 len(node))
                    insert(node, index, link)
        self.count_tracks()
        return ident

    def count_tracks(self):
        count = self.scene.find('audioTracks')
        if count is not None:
            total = str(sum(e.tag == 'audioTrack' for e in self.scene.iterfind('audio/*')))
            if count.text != total:
                touch(count)
                count.text = total

    def _order(self, elem):
        path = []
        while (parent := self.parents[elem]) is not None:
            path.append(next(i for i, child in enumerate(parent) if child is elem))
            elem = parent
        return tuple(reversed(path))

    def linked_tracks(self, elem):
        """Sound tracks that belong to `elem` or to layers inside it."""
        idents = {ident for link in elem.iter('linkedobjects') for ident in (link.text or '').split()}
        return [e for ident in sorted(idents) for e in self.ids.get(ident, ()) if e.tag == 'audioTrack']

    def delete(self, elem, force):
        self._movable(elem)
        tracks = [track for track in self.linked_tracks(elem) if track is not elem]
        self._delete(elem, force)
        for track in tracks:
            if track in self.parents:
                self._delete(track, force)
        self.count_tracks()

    def _delete(self, elem, force):
        subtree = set(elem.iter())
        ids = {e.get('id') for e in subtree if e.tag in _ID_TAGS}
        refs = [(p, e, attr, values) for candidate in self._ref_elements if candidate not in subtree
                for p, e, attr, values in _references(self.parents[candidate], candidate, self.ids, self.factory_ids)
                if not ids.isdisjoint(values)]
        blocking = {v for _, e, _, values in refs if e.tag not in _UI_REFS | {'target', 'linkedobjects'}
                    for v in values if v in ids}
        if blocking and not force:
            raise MotionError(f'Node is referenced ({", ".join(sorted(blocking))}); use force to remove references')
        if len(refs) > 1:
            refs.sort(key=lambda row: self._order(row[1]))
        for parent, ref, attr, values in refs:
            if ref.tag in {'target', 'affecting', 'collapseState'}:
                if ref in parent:
                    remove(parent, ref)
            elif attr is None:
                remaining = [v for v in values if v not in ids]
                if ref.tag == 'linkedobjects' and not remaining:
                    remove(parent, ref)
                    continue
                touch(ref)
                ref.text = ' '.join(remaining) or '0'
            else:
                default = ref.get('default', '0') if ref.tag == 'parameter' else '0'
                touch(ref)
                ref.set(attr, '0' if default in ids else default)
        remove(self.parents[elem], elem)
