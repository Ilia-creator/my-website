"""Презентации PrinceAI: Gemini придумывает слайды, а здесь из них собирается файл .pptx."""
import io
import re

from pptx import Presentation as PptxPresentation
from pptx.dml.color import RGBColor
from pptx.enum.shapes import MSO_SHAPE
from pptx.enum.text import MSO_ANCHOR, PP_ALIGN
from pptx.util import Emu, Inches, Pt

MAX_SLIDES = 15
MAX_BULLETS = 8

# Цвета тем (те же используются для превью в чате)
THEMES = {
    'royal': {'bg': '1E1838', 'title': 'F4D27A', 'text': 'ECE8F7', 'accent': '8B6CF0', 'muted': 'A79FC4'},
    'light': {'bg': 'FFFFFF', 'title': '1D1730', 'text': '3A3550', 'accent': '5B3CC4', 'muted': '8A84A0'},
    'dark': {'bg': '16181D', 'title': 'FFFFFF', 'text': 'C9CDD6', 'accent': '4F8CFF', 'muted': '7D8494'},
    'ocean': {'bg': '0B3B5A', 'title': 'FFFFFF', 'text': 'D6ECF7', 'accent': '35C2C1', 'muted': '8FB8CF'},
    'sunset': {'bg': 'FFF4EC', 'title': '7A2E1F', 'text': '4A2A22', 'accent': 'F07A3A', 'muted': 'A27A6C'},
}
DEFAULT_THEME = 'royal'

NAME = 'create_presentation'


def function(with_images=False):
    """Описание функции для Gemini (JSON Schema). with_images — можно ли просить картинки к слайдам."""
    slide = {
        'title': {'type': 'string', 'description': 'Slide title, a few words.'},
        'bullets': {
            'type': 'array', 'items': {'type': 'string'},
            'description': f'2 to 6 short bullet points (max {MAX_BULLETS}), each under ~15 words.',
        },
        'notes': {'type': 'string', 'description': 'Speaker notes: what to say on this slide.'},
    }
    if with_images:
        slide['image_query'] = {
            'type': 'string',
            'description': 'Optional. An English search query for a real photo or picture that illustrates this '
                           'slide, e.g. "Saturn rings Cassini" or "Roman Colosseum". Leave empty if no picture fits.',
        }
    return {
        'name': NAME,
        'description': (
            'Creates a PowerPoint (.pptx) presentation that the user can view and download. '
            'Call it whenever the user asks for a presentation, slides or a slide deck, '
            'and again with the full updated deck when they ask to change one.'
        ),
        'parameters_json_schema': {
            'type': 'object',
            'properties': {
                'title': {'type': 'string', 'description': 'Title of the presentation (title slide).'},
                'subtitle': {'type': 'string', 'description': 'Short subtitle for the title slide.'},
                'theme': {'type': 'string', 'enum': list(THEMES), 'description': 'Visual style. Default: royal.'},
                'slides': {
                    'type': 'array',
                    'description': f'Content slides in order (without the title slide), 3 to {MAX_SLIDES}.',
                    'items': {'type': 'object', 'properties': slide, 'required': ['title', 'bullets']},
                },
            },
            'required': ['title', 'slides'],
        },
    }


def _text(value, limit):
    return ' '.join(str(value or '').split())[:limit]


def clean_spec(args):
    """Проверяет данные от модели и обрезает лишнее. ValueError — если слайдов нет."""
    args = args if isinstance(args, dict) else {}
    slides = []
    for raw in (args.get('slides') or [])[:MAX_SLIDES]:
        if not isinstance(raw, dict):
            continue
        bullets = [_text(b, 300) for b in (raw.get('bullets') or [])[:MAX_BULLETS]]
        slide = {
            'title': _text(raw.get('title'), 120),
            'bullets': [b for b in bullets if b],
            'notes': str(raw.get('notes') or '').strip()[:2000],
            'image_query': _text(raw.get('image_query'), 100),
        }
        if slide['title'] or slide['bullets']:
            slides.append(slide)
    if not slides:
        raise ValueError('The presentation has no slides.')
    theme = args.get('theme') if args.get('theme') in THEMES else DEFAULT_THEME
    return {
        'title': _text(args.get('title'), 120) or 'Presentation',
        'subtitle': _text(args.get('subtitle'), 200),
        'theme': theme,
        'slides': slides,
    }


def filename(spec):
    name = re.sub(r'[^\w\- ]+', '', spec['title'], flags=re.UNICODE).strip().replace(' ', '_')
    return (name[:60] or 'presentation') + '.pptx'


# ---------- Сборка .pptx ----------

WIDTH, HEIGHT = Inches(13.333), Inches(7.5)  # 16:9


def _rgb(hex_color):
    return RGBColor.from_string(hex_color)


def _background(slide, colors):
    fill = slide.background.fill
    fill.solid()
    fill.fore_color.rgb = _rgb(colors['bg'])


def _rect(slide, left, top, width, height, color):
    shape = slide.shapes.add_shape(MSO_SHAPE.RECTANGLE, left, top, width, height)
    shape.fill.solid()
    shape.fill.fore_color.rgb = _rgb(color)
    shape.line.fill.background()
    return shape


def _textbox(slide, left, top, width, height, text, size, color, bold=False, align=PP_ALIGN.LEFT, anchor=MSO_ANCHOR.TOP):
    box = slide.shapes.add_textbox(left, top, width, height)
    frame = box.text_frame
    frame.word_wrap = True
    frame.vertical_anchor = anchor
    para = frame.paragraphs[0]
    para.alignment = align
    run = para.add_run()
    run.text = text
    run.font.size = Pt(size)
    run.font.bold = bold
    run.font.color.rgb = _rgb(color)
    run.font.name = 'Segoe UI'
    return box


def _bullet_size(bullets):
    longest = max((len(b) for b in bullets), default=0)
    if len(bullets) <= 3 and longest < 90:
        return 26
    if len(bullets) <= 5 and longest < 120:
        return 22
    return 18


def _picture(slide, data, width_px, height_px, left, top, max_w, max_h):
    # Вписываем картинку в рамку, сохраняя пропорции, и центрируем
    scale = min(max_w / width_px, max_h / height_px)
    w, h = int(width_px * scale), int(height_px * scale)
    slide.shapes.add_picture(io.BytesIO(data), left + (max_w - w) // 2, top + (max_h - h) // 2, w, h)


def build_pptx(spec, images=None):
    """images: {номер слайда (с 1): (JPEG-байты, ширина, высота)} — картинки к слайдам."""
    images = images or {}
    colors = THEMES[spec['theme']]
    deck = PptxPresentation()
    deck.slide_width, deck.slide_height = WIDTH, HEIGHT
    blank = deck.slide_layouts[6]
    margin = Inches(0.8)

    # Титульный слайд
    slide = deck.slides.add_slide(blank)
    _background(slide, colors)
    _rect(slide, 0, 0, Inches(0.35), HEIGHT, colors['accent'])
    _textbox(slide, margin + Inches(0.3), Inches(2.3), WIDTH - 2 * margin, Inches(1.8),
             spec['title'], 48, colors['title'], bold=True, anchor=MSO_ANCHOR.BOTTOM)
    _rect(slide, margin + Inches(0.3), Inches(4.25), Inches(1.6), Emu(Pt(4)), colors['accent'])
    if spec['subtitle']:
        _textbox(slide, margin + Inches(0.3), Inches(4.5), WIDTH - 2 * margin, Inches(1.2),
                 spec['subtitle'], 24, colors['text'])
    _textbox(slide, margin + Inches(0.3), HEIGHT - Inches(0.9), Inches(6), Inches(0.4),
             'Made with PrinceAI', 12, colors['muted'])

    # Слайды с содержанием
    total = len(spec['slides'])
    for number, item in enumerate(spec['slides'], start=1):
        slide = deck.slides.add_slide(blank)
        _background(slide, colors)
        _rect(slide, 0, 0, WIDTH, Inches(0.12), colors['accent'])
        _textbox(slide, margin, Inches(0.55), WIDTH - 2 * margin, Inches(1.1),
                 item['title'], 34, colors['title'], bold=True, anchor=MSO_ANCHOR.MIDDLE)
        _rect(slide, margin, Inches(1.7), Inches(1.1), Emu(Pt(3)), colors['accent'])

        picture = images.get(number)
        text_width = Inches(6.4) if picture else WIDTH - 2 * margin
        if picture:
            data, width_px, height_px = picture
            area_left, area_top = margin + Inches(6.8), Inches(2.0)
            area_w, area_h = WIDTH - margin - area_left, HEIGHT - Inches(3.2)
            _picture(slide, data, width_px, height_px, area_left, area_top, area_w, area_h)
            credit = item.get('image', {}).get('credit', '')
            if credit:
                _textbox(slide, area_left, area_top + area_h + Inches(0.1), area_w, Inches(0.5),
                         credit[:160], 9, colors['muted'], align=PP_ALIGN.CENTER)

        if item['bullets']:
            box = slide.shapes.add_textbox(margin, Inches(2.0), text_width, HEIGHT - Inches(2.9))
            frame = box.text_frame
            frame.word_wrap = True
            size = _bullet_size(item['bullets'])
            if picture:
                size = min(size, 20)  # колонка текста уже — шрифт чуть меньше
            for i, text in enumerate(item['bullets']):
                para = frame.paragraphs[0] if i == 0 else frame.add_paragraph()
                para.space_after = Pt(size * 0.6)
                dot = para.add_run()
                dot.text = '●  '
                dot.font.size = Pt(size * 0.6)
                dot.font.color.rgb = _rgb(colors['accent'])
                run = para.add_run()
                run.text = text
                run.font.size = Pt(size)
                run.font.color.rgb = _rgb(colors['text'])
                run.font.name = 'Segoe UI'

        _textbox(slide, WIDTH - margin - Inches(2), HEIGHT - Inches(0.75), Inches(2), Inches(0.4),
                 f'{number + 1} / {total + 1}', 12, colors['muted'], align=PP_ALIGN.RIGHT)
        notes = item['notes']
        if picture and item.get('image', {}).get('page'):
            notes = f"{notes}\n\nImage: {item['image']['credit']} — {item['image']['page']}".strip()
        if notes:
            slide.notes_slide.notes_text_frame.text = notes

    out = io.BytesIO()
    deck.save(out)
    return out.getvalue()
