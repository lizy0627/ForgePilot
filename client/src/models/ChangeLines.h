#pragma once

#include <QAbstractListModel>
#include <QStringList>

class ChangeLines : public QAbstractListModel {
    Q_OBJECT
    Q_PROPERTY(int count READ count NOTIFY changed)
    Q_PROPERTY(QList<int> changeStarts READ changeStarts NOTIFY changed)
    Q_PROPERTY(int maxOldColumns READ maxOldColumns NOTIFY changed)
    Q_PROPERTY(int maxNewColumns READ maxNewColumns NOTIFY changed)
public:
    using QAbstractListModel::QAbstractListModel;
    int count() const { return int(m_rows.size()); }
    int rowCount(const QModelIndex &parent = {}) const override { return parent.isValid() ? 0 : count(); }
    QList<int> changeStarts() const { return m_changeStarts; }
    int maxOldColumns() const { return m_oldColumns; }
    int maxNewColumns() const { return m_newColumns; }
    QHash<int, QByteArray> roleNames() const override;
    QVariant data(const QModelIndex &index, int role) const override;
    Q_INVOKABLE QString selectedText(int startLine, int startColumn, int endLine, int endColumn) const;
    void setTexts(const QString &before, const QString &after);
signals:
    void changed();
private:
    struct Row { int oldNumber, newNumber; bool changed; };
    QStringList m_old, m_new;
    QList<Row> m_rows;
    QList<int> m_changeStarts;
    int m_oldColumns = 0, m_newColumns = 0;
};
