// SPDX-License-Identifier: MIT

#include "providers/vk/VkChatServer.hpp"

#include "util/QStringHash.hpp"  // IWYU pragma: keep

namespace chatterino {

VkChatServer::VkChatServer()
    : pool_(QStringLiteral("vk"))
{
}

VkChatServer::~VkChatServer() = default;

std::shared_ptr<Channel> VkChatServer::getOrCreate(const QString &name)
{
    auto key = name.trimmed().toLower();
    if (key.isEmpty())
    {
        return Channel::getEmpty();
    }

    auto it = this->channels_.find(key);
    if (it != this->channels_.end())
    {
        if (auto existing = it->second.lock())
        {
            return existing;
        }
    }

    auto chan = std::make_shared<VkChannel>(key);
    this->channels_[key] = chan;
    chan->initialize();
    return chan;
}

}  // namespace chatterino
