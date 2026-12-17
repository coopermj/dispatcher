"""Connect Chromium's printed links to sections in the assembled PDF."""

from PyPDF2.generic import (
    ArrayObject, DecodedStreamObject, DictionaryObject, NameObject, NumberObject,
    RectangleObject,
)

from modules.link_queue import normalize_url


def _goto(page):
    return DictionaryObject({
        NameObject('/S'): NameObject('/GoTo'),
        NameObject('/D'): ArrayObject([page.indirect_reference, NameObject('/Fit')]),
    })


def append_section(writer, reader):
    """Resolve named anchors before another document can reuse their names."""
    start = len(writer.pages)
    for page in reader.pages:
        writer.add_page(page)
    # PyPDF2 keys clone translations by reader identity, which can be reused
    # once the source is released in a long sequence of PDFs.
    writer.reset_translation(reader)
    names = {str(name).lstrip('/'): reader.get_destination_page_number(dest)
             for name, dest in reader.named_destinations.items()}
    if not names:
        return
    for page in writer.pages[start:]:
        for ref in page.annotations or ():
            annotation = ref.get_object()
            if annotation.get('/Subtype') != '/Link':
                continue
            dest = annotation.get('/Dest')
            if '/A' in annotation and annotation['/A'].get('/S') == '/GoTo':
                dest = annotation['/A'].get('/D')
            if isinstance(dest, str):
                index = names.get(dest.lstrip('/'))
                if index is not None and 0 <= index < len(reader.pages):
                    annotation.pop('/Dest', None)
                    annotation[NameObject('/A')] = _goto(writer.pages[start + index])


def _page_labels(writer, page, labels, back=None):
    """Put clickable page numbers inside Chromium's 54pt right print margin."""
    resources = page['/Resources']
    fonts = resources.setdefault(NameObject('/Font'), DictionaryObject()).get_object()
    fonts[NameObject('/DispatchRef')] = DictionaryObject({
        NameObject('/Type'): NameObject('/Font'),
        NameObject('/Subtype'): NameObject('/Type1'),
        NameObject('/BaseFont'): NameObject('/Helvetica-Bold'),
    })
    right = float(page.mediabox.right)
    ceiling = float(page.mediabox.top) - 8
    # Chromium leaves a scaled, inverted coordinate system active. Restore
    # the page's original graphics state before drawing at annotation positions.
    commands = ['Q', 'q']
    buttons = []
    if back is not None:
        buttons.append((back, right - 153, 12, right - 54, f'Back to p. {back + 1}'))
    for target, y in sorted(labels.items(), key=lambda item: -item[1]):
        # One label per destination per page, even for a multi-line anchor.
        y = min(y - 6, ceiling - 28)
        if y < 8:
            break
        ceiling = y - 2
        buttons.append((target, right - 51, y, right - 5, f'p. {target + 1}'))
    for target, x, y, end, text in buttons:
        commands.append(f'0.93 g {x:.2f} {y:.2f} {end - x:.2f} 28 re f 0 g')
        commands.append(f'BT /DispatchRef 11 Tf {x + 5:.2f} {y + 10:.2f} Td ({text}) Tj ET')
        annotation = DictionaryObject({
            NameObject('/Type'): NameObject('/Annot'),
            NameObject('/Subtype'): NameObject('/Link'),
            NameObject('/Rect'): RectangleObject([x, y, end, y + 28]),
            NameObject('/Border'): ArrayObject([NumberObject(0)] * 3),
            NameObject('/A'): _goto(writer.pages[target]),
        })
        page.setdefault(NameObject('/Annots'), ArrayObject()).get_object().append(
            writer._add_object(annotation))

    stream = DecodedStreamObject()
    stream.set_data(('\n' + '\n'.join(commands) + '\nQ\n').encode('ascii'))
    contents = page.get('/Contents')
    save = DecodedStreamObject()
    save.set_data(b'q\n')
    streams = ArrayObject([writer._add_object(save)])
    if contents is not None:
        if isinstance(contents.get_object(), ArrayObject):
            streams.extend(contents.get_object())
        else:
            streams.append(contents)
    streams.append(writer._add_object(stream))
    page[NameObject('/Contents')] = streams


def add_navigation(writer, sections):
    """Use the writer's final page references, including multi-page sections."""
    targets = {normalize_url(s['url']): s['start_page'] for s in sections}
    outline = {}
    for section in sections:
        if section.get('resolved_url'):
            targets.setdefault(normalize_url(section['resolved_url']), section['start_page'])
        parent = outline.get(normalize_url(section.get('parent_url') or ''))
        outline[normalize_url(section['url'])] = writer.add_outline_item(
            section['title'], section['start_page'], parent=parent)

    main_pages = sections[1]['start_page'] if len(sections) > 1 else len(writer.pages)
    # The return destination is the first page that cites this section.
    sources = {}
    starts = set(targets.values())
    current = 0
    rewritten = 0
    for index, page in enumerate(writer.pages):
        labels = {}
        if index in starts:
            current = index
        for ref in page.annotations or ():
            annotation = ref.get_object()
            if annotation.get('/Subtype') != '/Link' or '/A' not in annotation:
                continue
            action = annotation['/A']
            if action.get('/S') != '/URI' or '/URI' not in action:
                continue
            target = targets.get(normalize_url(str(action['/URI'])))
            if target is None:
                continue
            annotation.pop('/Dest', None)
            annotation[NameObject('/A')] = _goto(writer.pages[target])
            if target > current:
                sources.setdefault(target, index)
            if index < main_pages <= target:
                rewritten += 1
                if '/Rect' in annotation:
                    y = float(annotation['/Rect'][1])
                    labels[target] = max(labels.get(target, y), y)
        if labels or current in sources:
            _page_labels(writer, page, labels, sources.get(current))
    return rewritten
