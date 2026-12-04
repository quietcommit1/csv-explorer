"""SQL editing widget with a line-number gutter and syntax highlighting."""

import re

from PySide6.QtCore import QRect, QRegularExpression, QStringListModel, Qt
from PySide6.QtGui import (
    QColor,
    QFontDatabase,
    QKeySequence,
    QPainter,
    QShortcut,
    QSyntaxHighlighter,
    QTextCharFormat,
    QTextCursor,
    QTextFormat,
)
from PySide6.QtWidgets import QCompleter, QPlainTextEdit, QTextEdit, QWidget

from csv_explorer.ingestion.reader import quote_identifier

_TOKEN = re.compile(r"""--.*|/\*.*?(?:\*/|$)|'(?:[^']|'')*(?:'|$)|"(?:[^"]|"")*(?:"|$)|\w+|\S""")
_TABLE_CONTEXT = re.compile(r"\b(?:FROM|JOIN|UPDATE|INTO|TABLE)\s+$", re.IGNORECASE)
_TABLE_REFERENCE = re.compile(r'\b(?:FROM|JOIN|UPDATE|INTO)\s+"?([\w]+)"?', re.IGNORECASE)
_QUALIFIER = re.compile(r'("?[\w]+"?)\.\s*$')
_KEYWORDS = (
    "SELECT", "FROM", "WHERE", "JOIN", "AS", "AND", "OR", "GROUP BY", "ORDER BY",
    "LIMIT", "ASC", "DESC", "DISTINCT", "IS NULL", "IS NOT NULL", "COUNT", "UPDATE", "SET",
)


class _SqlHighlight(QSyntaxHighlighter):
    def __init__(self, document):
        super().__init__(document)
        words = (
            "SELECT|FROM|WHERE|AS|AND|OR|NOT|IN|IS|NULL|LIKE|ORDER|BY|GROUP|"
            "HAVING|LIMIT|OFFSET|ASC|DESC|JOIN|LEFT|RIGHT|INNER|ON|DISTINCT|"
            "WITH|UNION|ALL|UPDATE|SET|CREATE|TABLE|DROP|INSERT|INTO|VALUES|"
            "DELETE|CASE|WHEN|THEN|ELSE|END|BETWEEN|CAST|OVER|PARTITION|"
            "COPY|TRUE|FALSE|COUNT|SUM|AVG|MIN|MAX"
        )
        self._tokens = QRegularExpression(
            rf'''(--.*|/\*|\*/)|('(?:[^']|'')*')|("(?:[^"]|"")*")|'''
            rf"(\b(?:{words})\b)|(\b[0-9]+(?:\.[0-9]+)?\b)",
            QRegularExpression.PatternOption.CaseInsensitiveOption,
        )
        self._comment_close = QRegularExpression(r"\*/")
        self._colors = tuple(map(QColor, ("#8997aa", "#a8d7a5", "#ecd4a3", "#9dc4ff", "#e2b1ef")))

    def highlightBlock(self, text):
        self.setCurrentBlockState(0)
        position = 0
        if self.previousBlockState() == 1:
            position = self._comment_end(text, 0, 0)
            if self.currentBlockState():
                return
        while (match := self._tokens.match(text, position)).hasMatch():
            start, position = match.capturedStart(), match.capturedEnd()
            if match.captured() == "/*":
                position = self._comment_end(text, start, position)
                continue
            group = match.lastCapturedIndex()
            self.setFormat(start, position - start, self._colors[group - 1])

    def _comment_end(self, text, start, content):
        match = self._comment_close.match(text, content)
        if not match.hasMatch():
            self.setCurrentBlockState(1)
            end = len(text.encode("utf-16-le", errors="surrogatepass")) // 2
        else:
            end = match.capturedEnd()
        self.setFormat(start, end - start, self._colors[0])
        return end


class _LineNumbers(QWidget):
    def paintEvent(self, event):
        self.parent().paint_line_numbers(event, self)


class SqlCodeEditor(QPlainTextEdit):
    def __init__(self):
        super().__init__()
        self.setFont(QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont))
        self.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        self.setPlaceholderText("SELECT * FROM t1 LIMIT 10;")
        self.default_table = None
        self._tables = {}
        self._suggestions = QStringListModel(self)
        self._completion = QCompleter(self._suggestions, self)
        self._completion.setWidget(self)
        self._completion.popup().setObjectName("sqlSuggestions")
        self._completion.setCaseSensitivity(Qt.CaseSensitivity.CaseInsensitive)
        self._completion.setMaxVisibleItems(9)
        self._completion.activated[str].connect(self._insert_completion)
        self._replacements = {}
        self._prefix_length = 0
        suggest = QShortcut(QKeySequence("Ctrl+Space"), self)
        suggest.activated.connect(lambda: self._suggest(force=True))
        self._gutter = _LineNumbers(self)
        self._highlight = _SqlHighlight(self.document())
        self.blockCountChanged.connect(self._resize_gutter)
        self.updateRequest.connect(self._update_gutter)
        self.cursorPositionChanged.connect(self._highlight_line)
        self._resize_gutter()
        self._highlight_line()

    def add_source(self, ref):
        self._tables[ref.name] = [column.name for column in ref.columns]

    def keyPressEvent(self, event):
        popup = self._completion.popup()
        if popup.isVisible() and event.modifiers() == Qt.KeyboardModifier.NoModifier:
            if event.key() in (Qt.Key.Key_Enter, Qt.Key.Key_Return, Qt.Key.Key_Tab):
                name = popup.currentIndex().data() or self._completion.currentCompletion()
                popup.hide()
                if name:
                    self._insert_completion(name)
                event.accept()
                return
            if event.key() == Qt.Key.Key_Escape:
                popup.hide()
                event.accept()
                return
        super().keyPressEvent(event)
        if event.text() or event.key() in (Qt.Key.Key_Backspace, Qt.Key.Key_Delete):
            self._suggest()
        else:
            popup.hide()

    def _suggest(self, force=False):
        popup = self._completion.popup()
        cursor = self.textCursor()
        if cursor.hasSelection():
            popup.hide()
            return
        start = QTextCursor(cursor)
        start.movePosition(QTextCursor.MoveOperation.StartOfBlock, QTextCursor.MoveMode.KeepAnchor)
        line = start.selectedText()
        tokens = list(_TOKEN.finditer(line))
        last = tokens[-1] if tokens and tokens[-1].end() == len(line) else None
        word = last.group() if last else ""
        if word.startswith(("'", "--", "/*")) or (
            word.startswith('"') and len(word) % 2 == 0 and word.endswith('"')
        ):
            popup.hide()
            return
        prefix = word if word.startswith('"') or word.isidentifier() else ""
        context = line[:-len(prefix)] if prefix else line
        table_only = bool(_TABLE_CONTEXT.search(context))
        qualifier = _QUALIFIER.search(context)
        if not (prefix or force or table_only or qualifier):
            popup.hide()
            return
        prefix_text = prefix[1:].replace('""', '"') if prefix.startswith('"') else prefix
        self._replacements = self._matches(table_only, qualifier)
        self._prefix_length = len(prefix.encode("utf-16-le", errors="surrogatepass")) // 2
        self._suggestions.setStringList(list(self._replacements))
        self._completion.setCompletionPrefix(prefix_text)
        if not self._completion.completionCount():
            popup.hide()
            return
        if not force and self._completion.completionCount() == 1:
            match = self._completion.currentCompletion()
            if match.casefold() == prefix_text.casefold() and not self._replacements[match]:
                popup.hide()
                return
        popup.setCurrentIndex(self._completion.completionModel().index(0, 0))
        rect = self.cursorRect()
        rect.setWidth(max(220, min(440, popup.sizeHintForColumn(0) + 28)))
        self._completion.complete(rect)

    def _matches(self, table_only, qualifier):
        if table_only:
            return dict.fromkeys(self._tables, None)
        if qualifier:
            tables = [qualifier[1].strip('"').lower()]
        else:
            tables = [
                name.lower().replace("csv_tbl_", "t", 1)
                for name in _TABLE_REFERENCE.findall(self.toPlainText())
                if name.lower().replace("csv_tbl_", "t", 1) in self._tables
            ]
            if not tables and self.default_table:
                tables = [self.default_table]
        columns = {
            name: quote_identifier(name)
            for table in dict.fromkeys(tables)
            for name in self._tables.get(table, ())
        }
        if not qualifier:
            for word in (*self._tables, *_KEYWORDS):
                columns.setdefault(word, None)
        return columns

    def _insert_completion(self, name):
        cursor = self.textCursor()
        cursor.setPosition(cursor.position() - self._prefix_length, QTextCursor.MoveMode.KeepAnchor)
        cursor.insertText(self._replacements[name] or name)
        self.setTextCursor(cursor)

    def _gutter_width(self):
        return 16 + self.fontMetrics().horizontalAdvance("9" * len(str(self.blockCount())))

    def _resize_gutter(self):
        width = self._gutter_width()
        self.setViewportMargins(width, 0, 0, 0)
        rect = self.contentsRect()
        self._gutter.setGeometry(QRect(rect.left(), rect.top(), width, rect.height()))

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._resize_gutter()

    def _update_gutter(self, rect, dy):
        if dy:
            self._gutter.scroll(0, dy)
        else:
            self._gutter.update(0, rect.y(), self._gutter.width(), rect.height())

    def _highlight_line(self):
        selection = QTextEdit.ExtraSelection()
        selection.format = QTextCharFormat()
        selection.format.setBackground(QColor("#283244"))
        selection.format.setProperty(QTextFormat.Property.FullWidthSelection, True)
        selection.cursor = QTextCursor(self.textCursor())
        selection.cursor.clearSelection()
        self.setExtraSelections([selection])
        self._gutter.update()

    def paint_line_numbers(self, event, gutter):
        painter = QPainter(gutter)
        painter.fillRect(event.rect(), QColor("#20252e"))
        painter.setFont(self.font())
        block = self.firstVisibleBlock()
        current = self.textCursor().blockNumber()
        offset = self.contentOffset()
        while block.isValid():
            top = round(self.blockBoundingGeometry(block).translated(offset).top())
            if top > event.rect().bottom():
                break
            height = round(self.blockBoundingRect(block).height())
            if top + height >= event.rect().top() and block.isVisible():
                number = block.blockNumber()
                painter.setPen(QColor("#d7e6fa" if number == current else "#8997aa"))
                painter.drawText(
                    0, top, gutter.width() - 7, height,
                    Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignTop, str(number + 1),
                )
            block = block.next()
