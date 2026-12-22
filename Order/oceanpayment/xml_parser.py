"""Strict, safe parsing of Oceanpayment XML (webhook body, order-status query reply).

Built directly on expat with every dangerous feature refused instead of relying on a library's
defaults: any DOCTYPE / entity declaration / external entity / processing-instruction-based
trick is rejected, the body size is capped BEFORE parsing, nesting is limited to
``<root><field>text</field>...</root>``, duplicate fields are rejected (signature confusion) and
only predefined XML entities (&amp; &lt; ...) are expanded.
"""
from xml.parsers import expat

MAX_BYTES = 64 * 1024
MAX_FIELDS = 80
MAX_VALUE_LEN = 4000


class XmlRejected(ValueError):
    """The body is not an acceptable flat Oceanpayment XML document."""


def parse_flat_xml(body, *, max_bytes=MAX_BYTES, root=None, container=None, allow_nested=False):
    """Parse ``body`` (bytes or str) into ``(root_tag, {field: text})``.

    ``container``: when set, the fields live in ``<root><container>...</container></root>``
    (the status query reply is ``<response><paymentInfo>...``); that child is flattened.
    Raises XmlRejected for anything else. ``root``: required root tag name, if given.
    ``allow_nested``: elements below a field (e.g. ``<networkToken><create_status>`` in a status
    query reply) are skipped instead of rejected; the signed fields are always top-level ones."""
    if isinstance(body, str):
        body = body.encode('utf-8')
    if not isinstance(body, (bytes, bytearray)):
        raise XmlRejected('not bytes')
    if len(body) > max_bytes:
        raise XmlRejected('too large')
    if not body.strip():
        raise XmlRejected('empty')
    try:
        text = bytes(body).decode('utf-8')
    except UnicodeDecodeError:
        raise XmlRejected('not utf-8')

    depth_names = []
    fields = {}
    state = {'root': None, 'text': [], 'containers': 0}
    field_depth = 2 if container is None else 3

    def refuse(*_args, **_kwargs):
        raise XmlRejected('forbidden xml construct')

    def start(name, attrs):
        depth_names.append(name)
        depth = len(depth_names)
        if depth == 1:
            state['root'] = name
            if root is not None and name != root:
                raise XmlRejected('unexpected root')
        elif container is not None and depth == 2:
            if name != container:
                raise XmlRejected('unexpected container')
            state['containers'] += 1
            if state['containers'] > 1:
                raise XmlRejected('more than one %s' % container)
        elif depth == field_depth:
            if name in fields:
                raise XmlRejected('duplicate field')
            if len(fields) >= MAX_FIELDS:
                raise XmlRejected('too many fields')
            fields[name] = None
            state['text'] = []
        elif not allow_nested:
            raise XmlRejected('nested element')

    def end(name):
        depth = len(depth_names)
        if depth == field_depth:
            fields[name] = ''.join(state['text'])
            if len(fields[name]) > MAX_VALUE_LEN:
                raise XmlRejected('value too long')
            state['text'] = []
        depth_names.pop()

    def chars(data):
        if len(depth_names) == field_depth:
            state['text'].append(data)

    parser = expat.ParserCreate()
    parser.buffer_text = True
    parser.StartElementHandler = start
    parser.EndElementHandler = end
    parser.CharacterDataHandler = chars
    parser.StartDoctypeDeclHandler = refuse
    parser.EntityDeclHandler = refuse
    parser.NotationDeclHandler = refuse
    parser.ExternalEntityRefHandler = refuse
    parser.UnparsedEntityDeclHandler = refuse
    parser.ProcessingInstructionHandler = refuse
    parser.SkippedEntityHandler = refuse if hasattr(parser, 'SkippedEntityHandler') else None
    try:
        parser.Parse(text, True)
    except expat.ExpatError:
        raise XmlRejected('malformed xml')
    if state['root'] is None:
        raise XmlRejected('no root')
    if container is not None and state['containers'] != 1:
        raise XmlRejected('missing %s' % container)
    return state['root'], {k: (v or '') for k, v in fields.items()}
