// SPDX-License-Identifier: MIT

#include "widgets/VkChatterListWidget.hpp"

#include "providers/vk/VkChannel.hpp"

#include <QLabel>
#include <QLineEdit>
#include <QListWidget>
#include <QVBoxLayout>

namespace chatterino {

VkChatterListWidget::VkChatterListWidget(const VkChannel *channel,
                                         QWidget *parent)
    : BaseWindow({}, parent)
{
    this->setWindowTitle("Chatter List - " + channel->getName());
    this->setAttribute(Qt::WA_DeleteOnClose);

    auto *layout = new QVBoxLayout();
    auto *search = new QLineEdit(this);
    search->setPlaceholderText("Search User...");
    auto *list = new QListWidget();
    auto *note = new QLabel(
        "VK Video does not provide a full viewer list. Showing everyone who "
        "wrote in the chat since you joined.");
    note->setWordWrap(true);

    auto names = channel->chatters();
    names.sort(Qt::CaseInsensitive);
    auto *title = new QLabel(QString("Chatters (%1)").arg(names.size()));

    auto fill = [list, names](const QString &query) {
        list->clear();
        for (const auto &n : names)
        {
            if (query.isEmpty() || n.contains(query, Qt::CaseInsensitive))
            {
                list->addItem(n);
            }
        }
    };
    fill({});
    QObject::connect(search, &QLineEdit::textChanged, this, fill);
    QObject::connect(list, &QListWidget::itemClicked, this,
                     [this](QListWidgetItem *item) {
                         this->userClicked(item->text());
                     });

    layout->addWidget(search);
    layout->addWidget(note);
    layout->addWidget(title);
    layout->addWidget(list);
    this->setLayout(layout);
}

}  // namespace chatterino
