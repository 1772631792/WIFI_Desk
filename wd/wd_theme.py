"""WiFiDesk 视觉 token 与 QSS 样式。"""
from PySide6.QtGui import QPalette, QColor
from PySide6.QtCore import Qt

DARK = {
    "background": "#0B0F14",
    "surface": "#141A22",
    "surface_alt": "#10161E",
    "elevated": "#1C2531",
    "elevated_hover": "#243140",
    "border": "#26313F",
    "border_strong": "#35465A",
    "text": "#F1F5FA",
    "subtext": "#93A2B7",
    "accent": "#5AA9FF",
    "accent_hover": "#7CBEFF",
    "accent_soft": "rgba(90,169,255,0.14)",
    "success": "#4ED6A4",
    "success_soft": "rgba(78,214,164,0.12)",
    "warning": "#F0BE6A",
    "warning_soft": "rgba(240,190,106,0.12)",
    "danger": "#FF7185",
    "danger_soft": "rgba(255,113,133,0.12)",
    "shadow": "rgba(0,0,0,140)",
}

LIGHT = {
    "background": "#F4F7FB",
    "surface": "#FFFFFF",
    "surface_alt": "#F8FAFD",
    "elevated": "#EDF1F6",
    "elevated_hover": "#E3EAF3",
    "border": "#DCE2EA",
    "border_strong": "#C4CFDD",
    "text": "#182230",
    "subtext": "#526276",
    "accent": "#245CCB",
    "accent_hover": "#1B4EB3",
    "accent_soft": "rgba(36,92,203,0.10)",
    "success": "#147C59",
    "success_soft": "rgba(20,124,89,0.10)",
    "warning": "#986300",
    "warning_soft": "rgba(152,99,0,0.10)",
    "danger": "#BB3046",
    "danger_soft": "rgba(187,48,70,0.10)",
    "shadow": "rgba(20,32,50,55)",
}


def tokens(theme: str) -> dict:
    return LIGHT if theme == "light" else DARK


def qss(theme: str) -> str:
    t = tokens(theme)
    return f"""
    QWidget {{
        background: {t['background']};
        color: {t['text']};
        font-family: "Segoe UI Variable", "Segoe UI", "Microsoft YaHei UI", sans-serif;
        font-size: 14px;
    }}
    QLabel {{
        background: transparent;
    }}
    QFrame#card, QFrame#heroCard, QWidget#deviceRow {{
        background: {t['surface']};
        border: 1px solid {t['border']};
        border-radius: 12px;
    }}
    QFrame#heroCard {{
        background: qlineargradient(x1:0, y1:0, x2:1, y2:1,
            stop:0 {t['surface']}, stop:0.55 {t['surface']}, stop:1 {t['elevated']});
    }}
    QWidget#titleBar {{
        background: transparent;
        border: none;
        border-bottom: 1px solid {t['border']};
        border-radius: 0;
    }}
    QFrame#emptyState {{
        background: {t['surface_alt']};
        border: 1px dashed {t['border_strong']};
        border-radius: 14px;
    }}
    QWidget#deviceRow {{
        border-left: 3px solid transparent;
    }}
    QWidget#deviceRow:hover {{
        background: {t['elevated']};
        border-color: {t['border_strong']};
        border-left: 3px solid {t['accent']};
    }}
    QWidget#toolbar {{
        background: {t['surface_alt']};
        border: none;
        border-bottom: 1px solid {t['border']};
        border-radius: 0;
    }}
    QFrame#toolGroup {{
        background: {t['surface']};
        border: 1px solid {t['border']};
        border-radius: 9px;
    }}
    QFrame#vSeparator {{
        background: {t['border']};
        border: none;
        margin: 3px 2px;
    }}
    QLabel#brand {{
        font-size: 18px;
        font-weight: 600;
        letter-spacing: 0.4px;
    }}
    QLabel#sessionTitle {{
        font-size: 15px;
        font-weight: 600;
    }}
    QLabel#eyebrow {{
        color: {t['subtext']};
        font-size: 11px;
        font-weight: 600;
        letter-spacing: 1.1px;
    }}
    QLabel#sectionTitle {{
        font-size: 17px;
        font-weight: 600;
    }}
    QLabel#subtext, QLabel#hint {{
        color: {t['subtext']};
        font-size: 13px;
    }}
    QLabel#avatar {{
        background: {t['accent_soft']};
        color: {t['accent']};
        border-radius: 10px;
        font-size: 16px;
        font-weight: 700;
    }}
    QLabel#emptyIcon {{
        color: {t['border_strong']};
        font-size: 34px;
        font-weight: 400;
    }}
    QLabel#pill, QLabel#pillSuccess, QLabel#pillWarn, QLabel#pillNeutral {{
        border-radius: 9px;
        padding: 3px 9px;
        font-size: 12px;
        font-weight: 600;
    }}
    QLabel#pill {{
        background: {t['accent_soft']};
        color: {t['accent']};
    }}
    QLabel#pillSuccess {{
        background: {t['success_soft']};
        color: {t['success']};
    }}
    QLabel#pillWarn {{
        background: {t['warning_soft']};
        color: {t['warning']};
    }}
    QLabel#pillNeutral {{
        background: {t['elevated']};
        color: {t['subtext']};
    }}
    QLabel#statusOk {{ color: {t['success']}; }}
    QLabel#statusWarn {{ color: {t['warning']}; }}
    QLabel#statusDanger {{ color: {t['danger']}; }}
    QPushButton {{
        background: {t['elevated']};
        color: {t['text']};
        border: 1px solid {t['border']};
        border-radius: 8px;
        padding: 7px 12px;
        min-height: 18px;
        font-weight: 500;
    }}
    QPushButton:hover {{
        background: {t['elevated_hover']};
        border-color: {t['border_strong']};
    }}
    QPushButton:pressed {{
        background: {t['accent_soft']};
        border-color: {t['accent']};
        color: {t['accent']};
    }}
    QPushButton:checked {{
        background: {t['accent_soft']};
        border-color: {t['accent']};
        color: {t['accent']};
    }}
    QPushButton:disabled {{
        color: {t['subtext']};
        background: {t['surface_alt']};
        border-color: {t['border']};
    }}
    QPushButton#primary {{
        background: {t['accent']};
        color: #FFFFFF;
        border: 1px solid {t['accent']};
        font-weight: 600;
    }}
    QPushButton#primary:hover {{
        background: {t['accent_hover']};
        border-color: {t['accent_hover']};
    }}
    QPushButton#primary:disabled {{
        background: {t['elevated']};
        color: {t['subtext']};
        border-color: {t['border']};
    }}
    QPushButton#ghost {{
        background: transparent;
        color: {t['subtext']};
        border: 1px solid transparent;
        padding: 7px 9px;
    }}
    QPushButton#ghost:hover {{
        background: {t['elevated']};
        color: {t['text']};
        border-color: {t['border']};
    }}
    QPushButton#ghost:checked {{
        background: {t['accent_soft']};
        color: {t['accent']};
        border-color: {t['accent']};
    }}
    QPushButton#danger {{
        background: {t['danger_soft']};
        color: {t['danger']};
        border: 1px solid {t['danger_soft']};
    }}
    QPushButton#danger:hover {{
        background: {t['danger']};
        color: #FFFFFF;
        border-color: {t['danger']};
    }}
    QPushButton#windowButton {{
        background: transparent;
        border: none;
        border-radius: 7px;
        padding: 4px 9px;
        min-width: 22px;
        font-size: 15px;
    }}
    QPushButton#windowButton:hover {{ background: {t['elevated']}; }}
    QPushButton#windowButtonClose {{
        background: transparent;
        border: none;
        border-radius: 7px;
        padding: 4px 9px;
        min-width: 22px;
        font-size: 15px;
    }}
    QPushButton#windowButtonClose:hover {{ background: {t['danger']}; color: #FFFFFF; }}
    QComboBox, QLineEdit, QSpinBox, QTextEdit {{
        background: {t['surface_alt']};
        color: {t['text']};
        border: 1px solid {t['border']};
        border-radius: 8px;
        padding: 6px 9px;
        min-height: 18px;
        selection-background-color: {t['accent']};
    }}
    QComboBox:hover, QLineEdit:hover, QSpinBox:hover, QTextEdit:hover {{
        border-color: {t['border_strong']};
    }}
    QComboBox::drop-down {{ border: none; width: 22px; }}
    QComboBox QAbstractItemView {{
        background: {t['surface']};
        color: {t['text']};
        border: 1px solid {t['border']};
        border-radius: 8px;
        padding: 4px;
        outline: 0;
        selection-background-color: {t['accent_soft']};
        selection-color: {t['text']};
    }}
    QCheckBox, QRadioButton {{ spacing: 8px; }}
    QCheckBox::indicator {{
        width: 16px;
        height: 16px;
        border: 1px solid {t['border_strong']};
        border-radius: 4px;
        background: {t['surface_alt']};
    }}
    QCheckBox::indicator:checked {{
        background: {t['accent']};
        border-color: {t['accent']};
    }}
    QScrollArea {{ background: transparent; border: none; }}
    QScrollBar:vertical {{ background: transparent; width: 8px; margin: 0; }}
    QScrollBar::handle:vertical {{ background: {t['border']}; border-radius: 4px; min-height: 24px; }}
    QScrollBar::handle:vertical:hover {{ background: {t['border_strong']}; }}
    QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{ height: 0; }}
    QScrollBar:horizontal {{ background: transparent; height: 8px; margin: 0; }}
    QScrollBar::handle:horizontal {{ background: {t['border']}; border-radius: 4px; min-width: 24px; }}
    QScrollBar::handle:horizontal:hover {{ background: {t['border_strong']}; }}
    QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal {{ width: 0; }}
    QLabel#mono {{
        font-family: "Cascadia Mono", "Consolas", monospace;
        letter-spacing: 0.4px;
        font-size: 14px;
        color: {t['accent']};
    }}
    QFrame#miniBar {{
        background: rgba(10, 14, 20, 235);
        border: 1px solid {t['border_strong']};
        border-radius: 16px;
    }}
    QFrame#miniBar QLabel {{ color: {t['subtext']}; font-size: 12px; }}
    QFrame#miniBar QPushButton {{
        background: transparent;
        color: {t['text']};
        border: none;
        padding: 3px 10px;
        border-radius: 10px;
        font-size: 13px;
    }}
    QFrame#miniBar QPushButton:hover {{ background: {t['elevated']}; }}
    QLabel#statusOverlay {{
        background: rgba(10, 14, 20, 220);
        color: {t['text']};
        border: 1px solid {t['border_strong']};
        border-radius: 12px;
        padding: 16px;
    }}
    QToolTip {{
        background: {t['elevated']};
        color: {t['text']};
        border: 1px solid {t['border']};
        padding: 5px 7px;
    }}
    """


def apply_theme(app, theme: str) -> None:
    t = tokens(theme)
    app.setStyle("Fusion")
    palette = QPalette()
    palette.setColor(QPalette.Window, QColor(t["background"]))
    palette.setColor(QPalette.WindowText, QColor(t["text"]))
    palette.setColor(QPalette.Base, QColor(t["surface"]))
    palette.setColor(QPalette.AlternateBase, QColor(t["elevated"]))
    palette.setColor(QPalette.Text, QColor(t["text"]))
    palette.setColor(QPalette.Button, QColor(t["elevated"]))
    palette.setColor(QPalette.ButtonText, QColor(t["text"]))
    palette.setColor(QPalette.Highlight, QColor(t["accent"]))
    palette.setColor(QPalette.HighlightedText, QColor("#FFFFFF"))
    palette.setColor(QPalette.Disabled, QPalette.Text, QColor(t["subtext"]))
    app.setPalette(palette)
    app.setStyleSheet(qss(theme))
