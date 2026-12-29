"""Generate synthetic multilingual invoice examples for all upload types."""
from pathlib import Path
from io import BytesIO
import random

from PIL import Image, ImageDraw, ImageEnhance, ImageFilter, ImageFont
from reportlab.lib.pagesizes import A4
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen import canvas

ROOT = Path(__file__).resolve().parents[1] / "data" / "samples"
ROOT.mkdir(parents=True, exist_ok=True)

DOCS = {
    "en": ["Supplier: Asha Foods", "Invoice No: AF-SAMPLE-01", "Date: 2026-12-21", "Amount: 4250.00", "PO Ref: PO101", "UPI: ashafoods@okaxis"],
    "hi": ["आपूर्तिकर्ता: Kaveri Dairy", "चालान संख्या: KD-SAMPLE-02", "दिनांक: २०२६-१२-२२", "कुल राशि: ३८५०.००", "पीओ संदर्भ: PO103", "यूपीआई: kaveridairy@oksbi"],
    "mr": ["पुरवठादार: Narmada Cleaning", "बीजक क्रमांक: NC-SAMPLE-03", "दिनांक: २०२६-१२-२३", "एकूण रक्कम: २९५०.००", "खरेदी आदेश: PO104", "यूपीआय आयडी: narmada.clean@okicici"],
}

def font(size: int):
    for path in [Path("C:/Windows/Fonts/mangal.ttf"), Path("C:/Windows/Fonts/arial.ttf"), Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf")]:
        if path.exists():
            return ImageFont.truetype(str(path), size)
    return ImageFont.load_default()

def text_lines(locale: str) -> str:
    return "\n".join(DOCS[locale]) + "\n"

def make_page(locale: str, size=(1200, 850), camera=False):
    image = Image.new("RGB", size, "white")
    draw = ImageDraw.Draw(image)
    draw.text((80, 55), "TAX INVOICE   /   SAMPLE COPY", fill="#2d4734", font=font(34))
    draw.line((80, 112, size[0]-80, 112), fill="#b9c7ba", width=2)
    for i, line in enumerate(DOCS[locale]):
        draw.text((95, 155+i*72), line, fill="#242a25", font=font(28))
    draw.text((95, 650), "Synthetic sample · No real payment details", fill="#777f78", font=font(18))
    if camera:
        image = image.rotate(-1.6, resample=Image.Resampling.BICUBIC, expand=False, fillcolor="#e4e0d7")
        image = ImageEnhance.Contrast(image).enhance(0.93).filter(ImageFilter.GaussianBlur(0.25))
    else:
        image = ImageEnhance.Contrast(image.convert("L")).enhance(1.5).convert("RGB")
    return image

for locale in DOCS:
    (ROOT / f"typed_{locale}.txt").write_text(text_lines(locale), encoding="utf-8")

    pdf_path = ROOT / f"pdf_{locale}.pdf"
    c = canvas.Canvas(str(pdf_path), pagesize=A4)
    c.setTitle(f"Synthetic invoice sample ({locale})")
    c.setFont("Helvetica-Bold", 17); c.drawString(48, 790, "TAX INVOICE  /  SAMPLE COPY")
    c.setStrokeColorRGB(.65,.75,.67); c.line(48,770,545,770)
    font_path = Path("C:/Windows/Fonts/mangal.ttf")
    if font_path.exists():
        try:
            pdfmetrics.registerFont(TTFont("InvoiceUnicode", str(font_path)))
            c.setFont("InvoiceUnicode", 13)
        except Exception:
            c.setFont("Helvetica", 13)
    else:
        c.setFont("Helvetica", 13)
    for index, line in enumerate(DOCS[locale]):
        c.drawString(55, 730-index*38, line)
    c.setFont("Helvetica", 9); c.drawString(55, 470, "Synthetic sample - no real payment details")
    c.save()

    make_page(locale, camera=False).save(ROOT / f"scan_{locale}.png", dpi=(300,300))
    make_page(locale, camera=True).save(ROOT / f"photo_{locale}.jpg", quality=88, dpi=(240,240))

print(f"Wrote {len(list(ROOT.iterdir()))} synthetic files to {ROOT}")
