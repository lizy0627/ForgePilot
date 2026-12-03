#include "RecordListModel.h"
#include <algorithm>
QVariant RecordListModel::data(const QModelIndex &index, int role) const
{ return index.isValid() && role == Qt::UserRole+1 ? QVariant(get(index.row())) : QVariant{}; }
QVariantMap RecordListModel::get(int row) const
{ return row >= 0 && row < count() ? m_rows[row] : QVariantMap{}; }
void RecordListModel::upsert(const QString &key, const QVariantMap &record)
{
    if (m_indices.contains(key)) {
        const int row=m_indices[key];
        for (auto it=record.begin(); it!=record.end(); ++it) m_rows[row].insert(it.key(),it.value());
        emit dataChanged(index(row),index(row),{Qt::UserRole+1});
    } else {
        const int row=count(); beginInsertRows({},row,row); m_rows.append(record); m_indices[key]=row;
        endInsertRows(); emit countChanged();
    }
}
void RecordListModel::mergePage(const QMap<qint64,QVariantMap> &page, const QString &idField)
{
    auto incoming = page.cbegin();
    while (incoming != page.cend()) {
        const auto position = std::lower_bound(m_rows.cbegin(), m_rows.cend(), incoming.key(),
            [&](const QVariantMap &record, qint64 id) {
                const auto field = record.constFind(idField);
                return field != record.cend() && field.value().toLongLong() < id;
            });
        const int row = int(position - m_rows.cbegin());
        const auto nextId = position != m_rows.cend() ? position->value(idField) : QVariant{};
        if (nextId.isValid() && nextId.toLongLong() == incoming.key()) {
            if (*position != incoming.value()) {
                m_rows[row] = incoming.value();
                emit dataChanged(index(row), index(row), {Qt::UserRole+1});
            }
            ++incoming;
            continue;
        }

        // Insert all consecutive new records ahead of the next existing row together.
        const auto end = nextId.isValid() ? page.lowerBound(nextId.toLongLong()) : page.cend();
        const int added = int(std::distance(incoming, end));
        beginInsertRows({}, row, row + added - 1);
        if (row < count()) {
            for (auto it = m_indices.begin(); it != m_indices.end(); ++it)
                if (it.value() >= row) it.value() += added;
        }
        m_rows.insert(row, added, QVariantMap{});
        for (int dest = row; incoming != end; ++dest, ++incoming) {
            m_rows[dest] = incoming.value();
            m_indices.insert(QString::number(incoming.key()), dest);
        }
        endInsertRows();
        emit countChanged();
    }
}
bool RecordListModel::remove(const QString &key)
{
    const auto found=m_indices.constFind(key);
    if(found==m_indices.cend()) return false;
    const int row=*found; beginRemoveRows({},row,row); m_rows.removeAt(row); m_indices.remove(key);
    for(auto it=m_indices.begin();it!=m_indices.end();++it) if(it.value()>row) --it.value();
    endRemoveRows(); emit countChanged(); return true;
}
void RecordListModel::clear()
{ beginResetModel(); m_rows.clear(); m_indices.clear(); endResetModel(); emit countChanged(); }
