// SPDX-License-Identifier: MIT

#pragma once

#include "widgets/BaseWindow.hpp"

#include <QString>

namespace chatterino {

class VkChannel;

/// Chatters of a VK Video Live chat seen during this session.
class VkChatterListWidget : public BaseWindow
{
    Q_OBJECT

public:
    VkChatterListWidget(const VkChannel *channel, QWidget *parent);

    Q_SIGNAL void userClicked(QString userLogin);
};

}  // namespace chatterino
