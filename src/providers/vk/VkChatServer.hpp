// SPDX-License-Identifier: MIT

#pragma once

#include "common/websockets/WebSocketPool.hpp"
#include "providers/vk/VkAuth.hpp"
#include "providers/vk/VkChannel.hpp"

#include <QObject>
#include <QString>

#include <memory>
#include <unordered_map>

namespace chatterino {

class VkChatServer : public QObject
{
public:
    VkChatServer();
    ~VkChatServer() override;

    /// Get (or create) the channel for the given VK Video Live channel name.
    std::shared_ptr<Channel> getOrCreate(const QString &name);

    VkAuth &auth()
    {
        return this->auth_;
    }

    WebSocketPool &pool()
    {
        return this->pool_;
    }

private:
    VkAuth auth_;
    WebSocketPool pool_;
    std::unordered_map<QString, std::weak_ptr<VkChannel>> channels_;
};

}  // namespace chatterino
