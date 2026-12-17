"""Round-trip through the actual merge, inspecting the saved PDF page references."""
from pathlib import Path
from PyPDF2 import PdfReader, PdfWriter

from modules.link_processor import LinkProcessor

MAIN = 'https://example.org/newsletter/'
ONE = 'https://news.example/article/café/?utm_source=email'
TWO = 'https://site.example/story?id=2'
EXTERNAL = 'https://site.example/story?id=3'


def _section(tmp_path, title, url, pages, links=(), parent=MAIN):
    path = tmp_path / f'{title}.pdf'
    writer = PdfWriter()
    for _ in range(pages):
        writer.add_blank_page(595, 842)
    for i, (page, link) in enumerate(links):
        writer.add_uri(page, link, [90, 700-i*15, 160, 715-i*15])
    with path.open('wb') as f:
        writer.write(f)
    return dict(title=title, pdf=str(path), url=url, parent_url=parent)


def _links(reader, index):
    for ref in reader.pages[index].annotations or ():
        link = ref.get_object()
        action = link['/A']
        if action['/S'] == '/URI':
            yield action['/URI']
        else:
            assert action['/S'] == '/GoTo'
            assert '/Dest' not in link and '/URI' not in action
            dest, fit = action['/D']
            assert fit == '/Fit'
            yield reader.get_page_number(dest.get_object()) + 1


async def test_newsletter_links_land_on_correct_pages_with_return_links(tmp_path):
    url = 'https://NEWS.EXAMPLE/article/caf%C3%A9#part'
    sections = [
        _section(tmp_path, 'Newsletter', MAIN, 2, [
            (1, url), (1, url), (1, TWO), (1, EXTERNAL)], parent=None),
        _section(tmp_path, 'First', ONE, 3, [(0, TWO)]),
        _section(tmp_path, 'Second', TWO, 1),
    ]
    path = tmp_path / 'out.pdf'
    assert await LinkProcessor(None).merge_sections(sections, path)
    pdf = PdfReader(path)
    assert len(pdf.pages) == 6
    assert list(_links(pdf, 1)) == [3, 3, 6, EXTERNAL, 3, 6]
    assert list(_links(pdf, 2)) == [6, 2]
    assert list(_links(pdf, 3)) == [2]
    assert list(_links(pdf, 4)) == [2]
    assert list(_links(pdf, 5)) == [2]
    assert [pdf.get_destination_page_number(b) for b in pdf.outline[1]] == [2, 5]
    assert 'p. 3' in pdf.pages[1].extract_text()
    assert 'Back to p. 2' in pdf.pages[5].extract_text()
    rects = [ref.get_object()['/Rect'] for ref in pdf.pages[1].annotations[-2:]]
    assert rects[1][3] < rects[0][1]


async def test_resolved_redirect_and_missing_section(tmp_path):
    sections = [
        _section(tmp_path, 'Newsletter', MAIN, 1, [(0, ONE), (0, TWO)], parent=None),
        dict(pdf=str(tmp_path / 'absent.pdf'), url=TWO),
        dict(_section(tmp_path, 'First', 'https://redirect.example/c', 1), resolved_url=ONE),
    ]
    path = tmp_path / 'out.pdf'
    assert await LinkProcessor(None).merge_sections(sections, path)
    assert list(_links(PdfReader(path), 0)) == [2, TWO, 2]


def test_relative_citations_resolve_using_document_base():
    from bs4 import BeautifulSoup
    soup = BeautifulSoup('<base href="https://news.example/article/">'
                         '<article><a href="story">report</a></article>', 'html.parser')
    links = LinkProcessor(None).extract_links(soup, MAIN)
    assert links[0]['url'] == 'https://news.example/article/story'


async def test_chromium_page_transform_does_not_move_button_text(tmp_path):
    from PyPDF2.generic import NameObject, DecodedStreamObject
    from modules.pdf_navigation import add_navigation
    writer = PdfWriter()
    page = writer.add_blank_page(595, 842)
    stream = DecodedStreamObject()
    stream.set_data(b'.24 0 0 -.24 0 842 cm\n')
    page[NameObject('/Contents')] = writer._add_object(stream)
    writer.add_uri(0, TWO, [100, 600, 135, 616])
    writer.add_blank_page(595, 842)
    add_navigation(writer, [dict(title='Main', url=MAIN, start_page=0),
                            dict(title='Two', url=TWO, start_page=1, parent_url=MAIN)])
    path = tmp_path / 'test.pdf'
    with path.open('wb') as f:
        writer.write(f)
    page = PdfReader(path).pages[0]
    positions = []
    def visit(text, cm, tm, font, size):
        if 'p. 2' in text:
            positions.append((cm[0]*tm[4] + cm[4], cm[3]*tm[5] + cm[5]))
    page.extract_text(visitor_text=visit)
    (x, y), = positions
    left, bottom, right, top = page.annotations[-1].get_object()['/Rect']
    assert left < x < right and bottom < y < top


async def test_named_anchors_are_local_to_each_captured_article(tmp_path):
    from PyPDF2.generic import NameObject
    sections = [_section(tmp_path, 'Main', MAIN, 1, [(0, ONE), (0, TWO)], parent=None)]
    for title, url in [('first', ONE), ('second', TWO)]:
        writer = PdfWriter()
        writer.add_blank_page(595, 842)
        writer.add_blank_page(595, 842)
        writer.add_named_destination('question-1', 1)
        writer.add_uri(0, url, [120, 420, 180, 433])
        annotation = writer.pages[0].annotations[0].get_object()
        del annotation['/A']
        annotation[NameObject('/Dest')] = NameObject('/question-1')
        path = tmp_path / f'{title}.pdf'
        with path.open('wb') as f:
            writer.write(f)
        sections.append(dict(title=title, url=url, pdf=str(path), parent_url=MAIN))
    out = tmp_path / 'merged.pdf'
    assert await LinkProcessor(None).merge_sections(sections, out)
    reader = PdfReader(out)
    assert list(_links(reader, 1)) == [3, 1]
    assert list(_links(reader, 3)) == [5, 1]


async def test_unmatched_newsletter_keeps_merged_pdf_and_original_links(tmp_path):
    out = tmp_path / 'newsletter.pdf'
    out.write_bytes(b'old copy')
    sections = [_section(tmp_path, 'Main', MAIN, 1, [(0, EXTERNAL)], parent=None),
                _section(tmp_path, 'First', ONE, 1, [(0, MAIN)])]
    assert await LinkProcessor(None).merge_sections(sections, out)
    pdf = PdfReader(out)
    assert len(pdf.pages) == 2
    assert list(_links(pdf, 0)) == [EXTERNAL]
    assert list(_links(pdf, 1)) == [MAIN]


async def test_partial_navigation_failure_rebuilds_from_originals(tmp_path, monkeypatch):
    from modules import pdf_navigation
    original = pdf_navigation.add_navigation

    def fail_after_rewriting(writer, sections):
        original(writer, sections)
        raise RuntimeError('interrupted rewrite')

    monkeypatch.setattr(pdf_navigation, 'add_navigation', fail_after_rewriting)
    sections = [_section(tmp_path, 'Main', MAIN, 1, [(0, TWO)], parent=None),
                _section(tmp_path, 'Second', TWO, 2)]
    out = tmp_path / 'newsletter.pdf'
    assert await LinkProcessor(None).merge_sections(sections, out)
    pdf = PdfReader(out)
    assert len(pdf.pages) == 3
    assert list(_links(pdf, 0)) == [TWO]


async def test_both_merges_fail_keeps_newsletter_for_upload(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock
    from modules import link_processor as lp
    monkeypatch.setattr(lp, 'DEBUG_DIR', tmp_path)
    monkeypatch.setattr(lp, 'MIN_PDF_SIZE_BYTES', 1)
    monkeypatch.setattr(lp, 'FOLLOW_ARTICLE_LINKS', True)
    monkeypatch.setattr(lp.asyncio, 'sleep', AsyncMock())
    source = _section(tmp_path, 'Main', MAIN, 2, [(0, TWO)], parent=None)
    data = Path(source["pdf"]).read_bytes()
    page = AsyncMock()
    page.url = MAIN
    page.content.return_value = f'<article><a href="{TWO}">Story</a></article>'
    async def render(path, **kwargs):

        Path(path).write_bytes(data)
    page.pdf.side_effect = render
    processor = LinkProcessor(AsyncMock())
    processor.capture_linked_pages = AsyncMock(return_value=[
        dict(pdf=str(tmp_path / 'missing.pdf'), url=TWO, blocked=None)])
    out = tmp_path / 'newsletter.pdf'
    assert await processor.process_article_with_links(MAIN, str(out), page=page)
    assert out.read_bytes() == data
    assert processor.link_to_page_map == {MAIN: 1}
