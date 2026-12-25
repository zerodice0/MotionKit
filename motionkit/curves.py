"""Read and edit Motion scalar curves without snapping times."""

from fractions import Fraction
from xml.etree.ElementTree import Element, SubElement

from .params import current, input_value, output_value, scalar, writable, write_scalar
from .xmlio import MotionError, insert, remove, touch


# Bundled Enabled channels use 0, linear Retime Value ramps use 1, and
# curved tangents use the omitted code. Motion's UI has not confirmed this map.
INTERPOLATIONS = {'constant': '0', 'linear': '1', 'bezier': None}
_INTERP_NAME = {code: name for name, code in INTERPOLATIONS.items()}
MISSING = object()


def ratio(value):
    return {'value': value.numerator, 'timescale': value.denominator}


def time_value(value):
    try:
        if isinstance(value, dict):
            if value.keys() != {'value', 'timescale'} or any(type(v) is not int for v in value.values()):
                raise ValueError
            if value['timescale'] <= 0:
                raise ValueError
            return Fraction(value['value'], value['timescale'])
        if type(value) in (int, float, str):
            return Fraction(str(value))
    except (ValueError, ZeroDivisionError):
        pass
    raise MotionError('Invalid time; expected seconds or a value/timescale pair')


def read_time(value):
    try:
        numerator, denominator, *_ = value.split()
        return Fraction(int(numerator), int(denominator))
    except (AttributeError, ValueError, ZeroDivisionError) as exc:
        raise MotionError(f'Invalid CMTime: {value!r}') from exc


def cmtime(value):
    n, d = value.numerator, value.denominator
    if not -(2**63) <= n < 2**63 or d >= 2**31:
        raise MotionError('Time is outside native CMTime range')
    return f'{n} {d} 1 0'


def optional_time(value):
    if value is None:
        return None
    try:
        return float(read_time(value))
    except MotionError:
        # Older templates can carry invalid CMTime sentinels.
        return None


def _observed_interp(code):
    if code in _INTERP_NAME:
        return _INTERP_NAME[code]
    try:
        return int(code)
    except ValueError:
        return code


def _input_interp(interp):
    if isinstance(interp, str) and interp.casefold() in INTERPOLATIONS:
        return INTERPOLATIONS[interp.casefold()]
    if type(interp) is int and 0 <= interp < 2**31:
        return str(interp)
    raise MotionError('interp must be constant, linear, bezier, or a native code')


def fields(op, required, optional=()):
    if not isinstance(op, dict) or any(not isinstance(key, str) for key in op):
        raise MotionError('Expected an object with named fields')
    missing = set(required) - op.keys()
    unexpected = op.keys() - set(required) - set(optional)
    if missing or unexpected:
        parts = []
        if missing:
            parts.append('missing fields: ' + ', '.join(sorted(missing)))
        if unexpected:
            parts.append('unknown fields: ' + ', '.join(sorted(unexpected)))
        raise MotionError('; '.join(parts))


def bool_value(value, name):
    if type(value) is not bool:
        raise MotionError(f'{name} must be true or false')
    return value


def timeline_value(fields, seconds, frame, fd):
    if (seconds in fields) == (frame in fields):
        raise MotionError(f'Provide exactly one of {seconds} or {frame}')
    return time_value(fields[seconds]) if seconds in fields else time_value(fields[frame]) * fd


def get_scalar(elem, spec, units, fd, times=None):
    result = {'explicit': elem is not None}
    keys = elem.findall('curve/keypoint') if elem is not None else []
    if keys:
        result['keyframes'] = []
        for key in keys:
            raw = key.findtext('time')
            time = read_time(raw)
            if times is not None:
                times.append(time)
            frame = time / fd
            result['keyframes'].append({
                'time': float(time), 'frame': int(frame) if frame.denominator == 1 else float(frame),
                'value': output_value(key.findtext('value'), units),
                'interp': _observed_interp(key.get('interpolation')),
            })
    else:
        result['value'] = output_value(current(elem, spec), units)
    return result


def key_specs(keys, fd):
    if not isinstance(keys, (list, tuple)) or not keys:
        raise MotionError('keys must be a nonempty list')
    result = {}
    for key in keys:
        fields(key, ('value',), ('frame', 'time', 'interp'))
        time = timeline_value(key, 'time', 'frame', fd)
        if time in result:
            raise MotionError('Duplicate keyframe time')
        cmtime(time)
        result[time] = (key['value'], _input_interp(key.get('interp', 'bezier')))
    return result


def edit_curve(elem, spec, units, keys, replace, fd):
    writable(elem, spec)
    curve = elem.find('curve')
    default = elem.get('default') or (spec[2] if spec else None)
    if curve is not None and curve.get('type') != '1':
        raise MotionError('Only native scalar curves can be edited')
    if curve is None:
        first_value = scalar(input_value(keys[min(keys)][0], units))
        attrs = {'type': '1'}
        if default is not None or spec is None:
            attrs['default'] = default or '0'
        attrs['value'] = current(elem, spec) or first_value
        curve = insert(elem, len(elem), Element('curve', attrs))
    if 'value' in elem.attrib:
        touch(elem)
        del elem.attrib['value']
    old = curve.findall('keypoint')
    points = {} if replace else {read_time(k.findtext('time')): k for k in old}
    count = curve.find('numberOfKeypoints')
    if count is None:
        count = insert(curve, 0, Element('numberOfKeypoints'))
    for time, (value, code) in keys.items():
        key = Element('keypoint', {'flags': '128' if code is None else '0'})
        if code is not None:
            key.attrib = {'interpolation': code, **key.attrib}
        SubElement(key, 'time').text = cmtime(time)
        SubElement(key, 'value').text = scalar(input_value(value, units))
        points[time] = key
    times = sorted(points)
    for i, time in enumerate(times):
        key = points[time]
        if time in keys and key.get('interpolation') is None:
            previous = time - times[i - 1] if i else (times[1] - time if len(times) > 1 else fd)
            following = times[i + 1] - time if i + 1 < len(times) else previous
            SubElement(key, 'inputTangentTime').text = scalar(-float(previous / 3))
            SubElement(key, 'inputTangentValue').text = '0'
            SubElement(key, 'outputTangentTime').text = scalar(float(following / 3))
            SubElement(key, 'outputTangentValue').text = '0'
    index = next((i for i, child in enumerate(curve) if child.tag == 'keypoint'), len(curve))
    for key in reversed(old):
        remove(curve, key)
    for i, time in enumerate(times, index):
        insert(curve, i, points[time])
    touch(count)
    count.text = str(len(times))


def clear_curve(elem, spec, units, value=MISSING):
    writable(elem, spec)
    if value is not MISSING:
        write_scalar(elem, scalar(input_value(value, units)))
        return
    if elem.find('curve') is not None:
        stored = current(elem, spec)
        if stored is None:
            raise MotionError('Curve has no static value; supply value explicitly')
        write_scalar(elem, stored)
