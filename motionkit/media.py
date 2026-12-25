"""Probe source media and build native clips and Image nodes."""

from pathlib import Path
from urllib.parse import quote
from xml.etree.ElementTree import Element, SubElement

from . import app
from .curves import bool_value, cmtime, time_value
from .graph import _IMAGE_FACTORY, _OUTPUT_FACTORY
from .params import integer, number, scalar
from .xmlio import MotionError, insert, xml_string


_ZERO = '0 1 1 0'
_STILL_OUT = '0 120000 1 0'
_GROUP = '8589938704'
_VALUE = '8589934610'
_CLIP_VALUE = '12884901888'
_MAX_TIMESCALE = 2**31 - 1


def probe(path):
    try:
        return app.call('probe', path=str(path))
    except app.AppError as exc:
        raise MotionError(f'Cannot read media {path}: {exc}') from exc


def _parameter(parent, name, ident, flags=_GROUP, default=None, value=None):
    elem = SubElement(parent, 'parameter', name=name, id=ident, flags=flags)
    if default is not None:
        elem.set('default', scalar(default))
    if value is not None:
        elem.set('value', scalar(value))
    return elem


def _metadata(elem, out, linked=None):
    SubElement(elem, 'flags').text = '0'
    if linked is not None:
        SubElement(elem, 'linkedobjects').text = linked
    SubElement(elem, 'timing', {'in': _ZERO, 'out': out, 'offset': _ZERO})
    SubElement(elem, 'foldFlags').text = '0' if linked is None else '16384'
    SubElement(elem, 'baseFlags').text = '524304'


def _clip(ident, name, file, width, height, still, duration, rate):
    clip = Element('clip', id=ident, name=name)
    SubElement(clip, 'relativeURL').text = quote(file)
    SubElement(clip, 'missingWidth').text = str(width)
    SubElement(clip, 'missingHeight').text = str(height)
    SubElement(clip, 'missingDuration').text = scalar(1 / 30 if still else float(duration))
    SubElement(clip, 'creationDuration').text = '1'
    SubElement(clip, 'mediaID')
    _metadata(clip, _STILL_OUT if still else cmtime(duration))
    _parameter(clip, 'Properties', '1')
    obj = _parameter(clip, 'Object', '2')
    _parameter(obj, 'Pixel Aspect Ratio', '104', _CLIP_VALUE, 1, 1)
    _parameter(obj, 'Frame Rate', '107', _CLIP_VALUE, 0, rate)
    _parameter(obj, 'Fixed Width', '114', _CLIP_VALUE, width, width)
    _parameter(obj, 'Fixed Height', '115', _CLIP_VALUE, height, height)
    _parameter(obj, 'Missing Is Still', '128', _VALUE, 0, int(still))
    return clip


def _retime(props, duration, fd, ident='304', flags='8590066066'):
    frames = duration / fd
    param = _parameter(props, 'Retime Value', ident, flags)
    curve = SubElement(param, 'curve', type='1', default='1', value='1', round='0', retimingExtrapolation='1')
    SubElement(curve, 'numberOfKeypoints').text = '2'
    for time, value in ((_ZERO, '1'), (cmtime(duration), scalar(float(frames + 1)))):
        key = SubElement(curve, 'keypoint', interpolation='1', flags='0')
        SubElement(key, 'time').text = time
        SubElement(key, 'value').text = value
    return frames


def _image(ident, name, width, height, out, linked=None):
    image = Element('scenenode', id=ident, name=name, version='5')
    SubElement(image, 'validTracks').text = '1'
    SubElement(image, 'aspectRatio').text = '1'
    _metadata(image, out, linked)
    props = _parameter(image, 'Properties', '1')
    channels = _parameter(props, 'Media', '324')
    source = _parameter(channels, 'Source Media', '300', '12901744656', 0)
    obj = _parameter(image, 'Object', '2')
    _parameter(obj, 'Width', '313', _VALUE, 1, width)
    _parameter(obj, 'Height', '314', _VALUE, 1, height)
    return image, props, source


def _factory(graph, uuid, description, version):
    if (factory := graph.factory_uuids.get(uuid)) is not None:
        return factory.get('id')
    factory = Element('factory', uuid=uuid)
    for tag, value in (('description', description), ('manufacturer', 'Apple'), ('version', version)):
        SubElement(factory, tag).text = value
    return graph._add_factory(factory)


def _audio_layer(graph, out):
    audio = graph.scene.find('audio')
    if audio is not None:
        return audio
    audio = Element('audio', id=graph._new_id(), name='Audio Layer')
    master = SubElement(audio, 'scenenode', id=graph._new_id(), name='Master', version='5',
                        factoryID=_factory(graph, _OUTPUT_FACTORY, 'Output', '1'))
    for elem in (master, audio):
        _metadata(elem, out)
        _parameter(elem, 'Properties', '1')
        _parameter(elem, 'Object', '2')
    insert(graph.scene, list(graph.scene).index(graph.scene.find('footage')), audio)
    return audio


def _audio_track(graph, ident, name, image, clip, out, duration, fd, frames):
    track = Element('audioTrack', id=ident, name=name)
    _metadata(track, out, image)
    props = _parameter(track, 'Properties', '1')
    _parameter(props, 'Media', '104', '77309476880', 0, int(clip))
    _retime(props, duration, fd, '109', '8590065682')
    # Motion leaves these out at their defaults, but edits need them in the file.
    obj = _parameter(track, 'Object', '2')
    _parameter(obj, 'Mute', '100', '12884901906', 0, 0)
    _parameter(obj, 'Level', '102', '12893290512', 1, 1)
    _parameter(obj, 'Pan', '103', '12884901904', 0, 0)
    audio = _audio_layer(graph, cmtime((frames - 1) * fd))
    insert(audio, graph._slot(audio, track, 0), track)
    graph.count_tracks()


def import_media(graph, parent, op, copy_media, fd, frames):
    path = op['file']
    if not isinstance(path, str) or not path:
        raise MotionError('file must be a nonempty path')
    try:
        source = Path(path).expanduser().absolute()
    except RuntimeError as exc:
        raise MotionError(f'Invalid media path: {path}') from exc
    name = xml_string(op.get('name', source.stem), 'name')
    if not source.is_file():
        raise MotionError(f'Media file does not exist: {source}')
    info = probe(source)
    width, height = (integer(info.get(key), key, 1) for key in ('width', 'height'))
    sound = bool_value(op.get('audio', True), 'audio') and info.get('hasAudio')
    still = info.get('still')
    if type(still) is not bool:
        raise MotionError('Invalid media type')
    rate, duration = 30, None
    end = (frames - 1) * fd
    if not still:
        duration = time_value(info.get('durationTime', info.get('duration')))
        rate = number(info.get('frameRate'), 'Media frame rate', 0)
        if duration <= 0 or rate <= 0:
            raise MotionError('Video duration and frame rate must be positive')
        if duration.denominator > _MAX_TIMESCALE:
            duration = duration.limit_denominator(_MAX_TIMESCALE)
        end = min(end, max(0, duration - fd))
    if end.denominator > _MAX_TIMESCALE:
        end = end.limit_denominator(_MAX_TIMESCALE)
    track = graph._new_id() if sound else None
    image, props, channel = _image(graph._new_id(), name, width, height, cmtime(end), track)
    # The first layer is in front; at the end a background would hide the new one.
    slot = graph._slot(parent, image, op.get('index', 0))
    file = copy_media(source)
    footage = graph.scene.find('footage')
    if footage is None:
        footage = Element('footage', id=graph._new_id(), name='Media Layer')
        _metadata(footage, cmtime((frames - 1) * fd))
        _parameter(footage, 'Properties', '1')
        _parameter(footage, 'Object', '2')
        insert(graph.scene, len(graph.scene), footage)
    clip = _clip(graph._new_id(), name, file, width, height, still, duration, rate)
    insert(footage, graph._slot(footage, clip, None), clip)
    channel.set('value', clip.get('id'))
    if not still:
        _parameter(props, 'Duration Cache', '320', _VALUE, 0, float(_retime(props, duration, fd)))
    image.set('factoryID', _factory(graph, _IMAGE_FACTORY, 'Image', '5'))
    insert(parent, slot, image)
    result = {'id': image.get('id'), 'file': file, 'width': width, 'height': height, 'still': still}
    if not still:
        result.update(duration=float(duration), frameRate=rate)
    if sound:
        _audio_track(graph, track, name, image.get('id'), clip.get('id'), cmtime(end), duration, fd,
                     frames)
        result['audio'] = track
    return result
