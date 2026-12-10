"""Remplissage du reçu fiscal Cerfa n°11580 (2041-RD) pour l'abandon de frais.

Le PDF officiel n'a pas de champs : on superpose le texte aux emplacements
mesurés sur le modèle cerfa/2041-rd.pdf (version N°11580*05).
Si le modèle change, les coordonnées sont à revoir.
"""
import io
import os

from pypdf import PdfReader, PdfWriter
from reportlab.lib.utils import ImageReader
from reportlab.pdfbase.pdfmetrics import stringWidth
from reportlab.pdfgen import canvas

TEMPLATE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "cerfa", "2041-rd.pdf")
HEIGHT = 842
FONT = "Helvetica-Bold"
# Cadre « Date et signature » (page 2)
SIGN_DATE_X, SIGN_DATE_TOP = 309, 631
SIGN_X, SIGN_TOP, SIGN_W, SIGN_H = 392, 614, 126, 78

UNITS = ["zéro", "un", "deux", "trois", "quatre", "cinq", "six", "sept", "huit", "neuf",
         "dix", "onze", "douze", "treize", "quatorze", "quinze", "seize"]
TENS = {2: "vingt", 3: "trente", 4: "quarante", 5: "cinquante", 6: "soixante", 8: "quatre-vingt"}


def _below_100(n):
    if n < 17:
        return UNITS[n]
    if n < 20:
        return "dix-" + UNITS[n - 10]
    ten, unit = divmod(n, 10)
    if ten in (7, 9):
        ten, unit = ten - 1, unit + 10
    word = TENS[ten]
    if unit == 0:
        return word + ("s" if ten == 8 else "")
    if unit in (1, 11) and ten != 8:
        return f"{word} et {_below_100(unit)}"
    return f"{word}-{_below_100(unit)}"


def _below_1000(n):
    hundreds, rest = divmod(n, 100)
    if not hundreds:
        return _below_100(rest)
    word = "cent" if hundreds == 1 else UNITS[hundreds] + " cent"
    if not rest:
        return word + ("s" if hundreds > 1 else "")
    return f"{word} {_below_100(rest)}"


def number_in_words(n):
    if n < 1000:
        return _below_1000(n)
    thousands, rest = divmod(n, 1000)
    if thousands == 1:
        word = "mille"
    else:
        # « cent » et « vingt » restent invariables devant « mille »
        prefix = _below_1000(thousands)
        if prefix.endswith(("cents", "vingts")):
            prefix = prefix[:-1]
        word = prefix + " mille"
    return f"{word} {_below_1000(rest)}" if rest else word


def amount_in_words(amount):
    euros, cents = divmod(int(round(amount * 100)), 100)
    text = f"{number_in_words(euros)} euro{'s' if euros > 1 else ''}"
    if cents:
        text += f" et {number_in_words(cents)} centime{'s' if cents > 1 else ''}"
    return text


def _write(c, x, top, text, max_width, size=9):
    """Écrit sur un fond blanc (masque les pointillés), en réduisant si trop long."""
    text = (text or "").strip()
    if not text:
        return
    while size > 5 and stringWidth(text, FONT, size) > max_width:
        size -= 0.25
    c.setFillColorRGB(1, 1, 1)
    c.rect(x - 1, HEIGHT - top - 10, stringWidth(text, FONT, size) + 2, 9.5, stroke=0, fill=1)
    c.setFillColorRGB(0, 0, 0.55)
    c.setFont(FONT, size)
    c.drawString(x, HEIGHT - top - 8.5, text)


def _tick(c, x, top):
    c.setFillColorRGB(0, 0, 0.55)
    c.setFont(FONT, 11)
    c.drawString(x + 0.5, HEIGHT - top - 8.5, "X")


def build_receipt(org, donor, number, amount, donation_date, signature=None, signed_on=None):
    """Retourne les octets du PDF rempli. Dates au format AAAA-MM-JJ.

    signature : chemin de l'image tampon + signature ; sans elle, le cadre reste vide.
    """
    layers = [io.BytesIO(), io.BytesIO()]

    c = canvas.Canvas(layers[0], pagesize=(595, HEIGHT))
    _write(c, 450, 115, number, 110, 11)
    _write(c, 165, 161, org["name"], 395)
    _write(c, 165, 183, org["registration"], 395)
    _write(c, 48, 210, org["street_number"], 40)
    _write(c, 138, 210, org["street"], 435)
    _write(c, 99, 224, org["zip"], 75)
    _write(c, 228, 224, org["city"], 330)
    _write(c, 62, 235, org["country"], 120)
    # Objet : deux lignes disponibles
    words, first = org["purpose"].split(), []
    while words and stringWidth(" ".join(first + words[:1]), FONT, 9) <= 490:
        first.append(words.pop(0))
    _write(c, 70, 249, " ".join(first), 490)
    _write(c, 34, 259, " ".join(words), 525)
    _tick(c, 34, 390.6)    # œuvre ou organisme d'intérêt général
    _tick(c, 63.6, 339.7)  # association loi 1901
    c.save()

    c = canvas.Canvas(layers[1], pagesize=(595, HEIGHT))
    _write(c, 64, 243, donor["last_name"], 232)
    _write(c, 353, 243, donor["first_name"], 200)
    _write(c, 48, 273, donor["street_number"], 40)
    _write(c, 136, 273, donor["street"], 430)
    _write(c, 99, 287, donor["zip"], 70)
    _write(c, 230, 287, donor["city"], 325)
    _write(c, 62, 302, donor["country"], 130)
    figures = f"{amount:,.2f}".replace(",", " ").replace(".", ",")
    _write(c, 153 - stringWidth(figures, FONT, 10), 355, figures, 120, 10)
    words_amount = amount_in_words(amount)
    _write(c, 353, 355, words_amount[0].upper() + words_amount[1:], 208)
    year, month, day = donation_date.split("-")
    _write(c, 182, 377, f"{day} / {month} / {year}", 90)
    _tick(c, 99.4, 439.6)  # article 200 du CGI
    _tick(c, 482.9, 476.5)  # forme du don : autres
    _tick(c, 34, 533.4)    # frais engagés par les bénévoles
    if signature:
        y, m, d = signed_on.split("-")
        _write(c, SIGN_DATE_X, SIGN_DATE_TOP, f"{d} / {m} / {y}", 90)
        c.drawImage(ImageReader(signature), SIGN_X, HEIGHT - SIGN_TOP - SIGN_H, SIGN_W, SIGN_H,
                    mask="auto", preserveAspectRatio=True, anchor="nw")
    c.save()  # sans signature : date et cadre à remplir à la main

    writer = PdfWriter(clone_from=PdfReader(TEMPLATE))
    for page, layer in zip(writer.pages, layers):
        layer.seek(0)
        page.merge_page(PdfReader(layer).pages[0])
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()
