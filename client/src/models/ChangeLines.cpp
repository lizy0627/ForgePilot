#include "ChangeLines.h"
#include <climits>
#include <utility>

namespace {
enum Role { OldNumber = Qt::UserRole + 1, NewNumber, OldText, NewText, OldChanged, NewChanged };

// Keep the terminator in the comparison key. An empty file has zero lines,
// and adding a final newline changes the last line without inventing another.
QStringList splitLines(const QString &text, int &maxColumns)
{
    QStringList lines;
    int start = 0, columns = 0;
    maxColumns = 0;
    for (int i = 0; i < text.size(); ++i) {
        const QChar c = text.at(i);
        if (c != '\n' && c != '\r') {
            if (c == '\t') columns += 8 - columns % 8;
            else columns += c.unicode() >= 0x1100 ? 2 : 1;
            continue;
        }
        if (c == '\r' && i + 1 < text.size() && text.at(i + 1) == '\n') ++i;
        lines.append(text.sliced(start, i + 1 - start));
        start = i + 1;
        maxColumns = qMax(maxColumns, columns);
        columns = 0;
    }
    if (start < text.size()) lines.append(text.sliced(start));
    maxColumns = qMax(maxColumns, columns);
    return lines;
}

QString displayLine(const QStringList &lines, int number)
{
    if (!number) return {};
    const auto &line = lines.at(number - 1);
    auto size = line.size();
    if (size && line.at(size - 1) == '\n') --size;
    if (size && line.at(size - 1) == '\r') --size;
    return line.left(size);
}

struct Range { int oldBegin, oldEnd, newBegin, newEnd; };

// For sparse edits, follow the shortest edit path before considering rare
// anchors. A single moved statement must not displace thousands of equal
// lines. Bound the Myers search so large rewrites fall back to anchors.
bool matchSparseEdits(const QStringList &before, const QStringList &after, QList<int> &matches)
{
    constexpr int limit = 32;
    if (qAbs(before.size() - after.size()) > limit) return false;
    struct Path {
        int removed = 0, added = 0, matched = 0;
        const Path *previous = nullptr;
    };
    Path paths[limit + 1][limit + 1];
    for (int edits = 0; edits <= limit; ++edits) {
        for (int removed = 0; removed <= edits; ++removed) {
            const int added = edits - removed;
            auto &path = paths[removed][added];
            path.removed = removed;
            path.added = added;
            // With fixed edit counts, only the furthest match can advance the frontier.
            if (removed) path.previous = &paths[removed - 1][added];
            if (added && (!path.previous || paths[removed][added - 1].matched > path.previous->matched))
                path.previous = &paths[removed][added - 1];
            if (path.previous) path.matched = path.previous->matched;
            while (removed + path.matched < before.size() && added + path.matched < after.size()
                   && before.at(removed + path.matched) == after.at(added + path.matched))
                ++path.matched;
            if (removed + path.matched != before.size() || added + path.matched != after.size()) continue;
            for (const auto *p = &path; p; p = p->previous) {
                for (int i = p->previous ? p->previous->matched : 0; i < p->matched; ++i)
                    matches[p->removed + i] = p->added + i;
            }
            return true;
        }
    }
    return false;
}

// Anchor on the least frequent common line, preferring an occurrence near
// the middle. Code declarations make better anchors than repeated braces.
// Splitting around anchors keeps both files in order and uses linear storage.
QPair<int, int> findAnchor(const QStringList &before, const QStringList &after, const Range &r)
{
    const int oldMiddle = (r.oldBegin + r.oldEnd) / 2;
    const int newMiddle = (r.newBegin + r.newEnd) / 2;
    struct Occurrences { int count = 0, oldAt = -1, newAt = -1; };
    QHash<QString, Occurrences> counts;
    for (int i = r.oldBegin; i < r.oldEnd; ++i) {
        auto &occ = counts[before.at(i)];
        ++occ.count;
        if (occ.oldAt < 0 || qAbs(i - oldMiddle) < qAbs(occ.oldAt - oldMiddle)) occ.oldAt = i;
    }
    for (int i = r.newBegin; i < r.newEnd; ++i) {
        auto it = counts.find(after.at(i));
        if (it == counts.end()) continue;
        ++it->count;
        if (it->newAt < 0 || qAbs(i - newMiddle) < qAbs(it->newAt - newMiddle)) it->newAt = i;
    }
    int frequency = INT_MAX, distance = INT_MAX;
    QPair<int, int> best{-1, -1};
    for (const auto &occ : std::as_const(counts)) {
        if (occ.newAt < 0) continue;
        const int d = qAbs(occ.oldAt - oldMiddle) + qAbs(occ.newAt - newMiddle);
        if (occ.count < frequency || (occ.count == frequency
                && (d < distance || (d == distance && occ.oldAt < best.first)))) {
            frequency = occ.count;
            distance = d;
            best = {occ.oldAt, occ.newAt};
        }
    }
    return best;
}

QList<int> matchingLines(const QStringList &before, const QStringList &after)
{
    QList<int> matches(before.size(), -1);
    if (matchSparseEdits(before, after, matches)) return matches;
    QList<Range> pending{{0, int(before.size()), 0, int(after.size())}};
    while (!pending.isEmpty()) {
        auto r = pending.takeLast();
        while (r.oldBegin < r.oldEnd && r.newBegin < r.newEnd
                && before.at(r.oldBegin) == after.at(r.newBegin))
            matches[r.oldBegin++] = r.newBegin++;
        while (r.oldBegin < r.oldEnd && r.newBegin < r.newEnd
                && before.at(r.oldEnd - 1) == after.at(r.newEnd - 1))
            matches[--r.oldEnd] = --r.newEnd;
        if (r.oldBegin == r.oldEnd || r.newBegin == r.newEnd) continue;
        const auto [oldAt, newAt] = findAnchor(before, after, r);
        if (oldAt < 0) continue;
        matches[oldAt] = newAt;
        pending.append({r.oldBegin, oldAt, r.newBegin, newAt});
        pending.append({oldAt + 1, r.oldEnd, newAt + 1, r.newEnd});
    }
    return matches;
}
}

QHash<int, QByteArray> ChangeLines::roleNames() const
{
    return {{OldNumber, "oldNumber"}, {NewNumber, "newNumber"}, {OldText, "oldText"},
            {NewText, "newText"}, {OldChanged, "oldChanged"}, {NewChanged, "newChanged"}};
}

QVariant ChangeLines::data(const QModelIndex &index, int role) const
{
    if (!index.isValid() || index.row() >= count()) return {};
    const auto &row = m_rows.at(index.row());
    switch (role) {
    case OldNumber: return row.oldNumber;
    case NewNumber: return row.newNumber;
    case OldText: return displayLine(m_old, row.oldNumber);
    case NewText: return displayLine(m_new, row.newNumber);
    case OldChanged: return row.oldNumber && row.changed;
    case NewChanged: return row.newNumber && row.changed;
    default: return {};
    }
}

QString ChangeLines::selectedText(int startLine, int startColumn, int endLine, int endColumn) const
{
    // TextInput and QString use UTF-16 offsets. Use the original lines so the
    // selected range includes real line endings but no alignment placeholders.
    if (startLine < 1 || endLine < startLine || endLine > m_new.size()) return {};
    if (startLine == endLine) return m_new.at(startLine - 1).mid(startColumn, endColumn - startColumn);
    auto text = m_new.at(startLine - 1).mid(startColumn);
    for (int i = startLine; i < endLine - 1; ++i) text += m_new.at(i);
    return text + m_new.at(endLine - 1).left(endColumn);
}

void ChangeLines::setTexts(const QString &before, const QString &after)
{
    beginResetModel();
    m_rows.clear();
    m_changeStarts.clear();
    m_old = splitLines(before, m_oldColumns);
    m_new = splitLines(after, m_newColumns);
    const auto matches = matchingLines(m_old, m_new);
    int oldAt = 0, newAt = 0;
    auto appendChanges = [&](int oldEnd, int newEnd) {
        if (oldAt < oldEnd || newAt < newEnd) m_changeStarts.append(count());
        while (oldAt < oldEnd || newAt < newEnd)
            m_rows.append({oldAt < oldEnd ? ++oldAt : 0, newAt < newEnd ? ++newAt : 0, true});
    };
    for (int i = 0; i < matches.size(); ++i) {
        if (matches.at(i) < 0) continue;
        appendChanges(i, matches.at(i));
        m_rows.append({++oldAt, ++newAt, false});
    }
    appendChanges(int(m_old.size()), int(m_new.size()));
    endResetModel();
    emit changed();
}
