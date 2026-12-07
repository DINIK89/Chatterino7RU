// SPDX-License-Identifier: MIT

#pragma once

#include <pajlada/signals/signal.hpp>

#include "common/Channel.hpp"

#include <QHash>
#include <QSet>
#include <QStringList>
#include <QString>
#include <QTimer>

#include <deque>
#include <cstdint>
#include <memory>

class QJsonObject;

namespace chatterino {

/// A channel on VK Video Live (live.vkvideo.ru).
///
/// Chat is read anonymously through the Centrifugo websocket the site itself
/// uses (`pubsub.live.vkvideo.ru`).
class VkChannel : public Channel
{
public:
    explicit VkChannel(const QString &name);
    ~VkChannel() override;

    VkChannel(const VkChannel &) = delete;
    VkChannel &operator=(const VkChannel &) = delete;

    /// Resolve the channel and connect to chat.
    void initialize();

    const QString &getDisplayName() const override
    {
        return this->displayName_;
    }

    struct StreamData {
        bool isLive = false;
        QString title;
        quint64 viewerCount = 0;
    };
    const StreamData &streamData() const
    {
        return this->streamData_;
    }
    pajlada::Signals::NoArgSignal streamDataChanged;

    /// Moderation through the site API (needs a moderator login).
    /// action: "ban", "timeout" or "unban"; seconds only for "timeout".
    void moderate(const QString &action, const QString &nick, int seconds);

    /// VK user id of a nickname seen in this chat (empty if unknown).
    QString userIdFor(const QString &nick) const;

    /// Nicknames that wrote in this chat during this session.
    QStringList chatters() const;

    bool hasModRights() const override;
    /// Deletes a chat message (needs moderator login).
    void deleteMessage(const QString &messageID);

    bool canSendMessage() const override;
    bool isWritable() const override;
    void sendMessage(const QString &message) override;
    bool canReconnect() const override;
    void reconnect() override;

    std::shared_ptr<VkChannel> sharedFromThis();
    std::weak_ptr<VkChannel> weakFromThis();

    // Called from the websocket listener (GUI thread).
    void onWsOpen(uint64_t generation);
    void onWsText(uint64_t generation, const QByteArray &data);
    void onWsClosed(uint64_t generation);

private:
    void resolveChannel();
    void refreshStreamData();
    void loadHistory();
    void noteChatter(const QString &nick, const QString &userID);
    void fetchTokenAndConnect();
    void openSocket(const QString &token);
    void scheduleReconnect();
    void handleFrame(const QByteArray &frame);
    void handlePush(const QJsonObject &push);
    bool markSeen(const QString &id);
    void sendViaSite(const QString &text, const QString &token);
    StreamData streamData_;
    QTimer streamTimer_;
    QSet<QString> chatterSet_;
    QStringList chatterNames_;
    QHash<QString, QString> nickIds_;
    void postMessage(const QString &text, const QString &streamID);

    QString displayName_;
    uint64_t ownerID_ = 0;

    uint64_t generation_ = 0;
    QString token_;
    bool connecting_ = false;
    bool stopped_ = false;

    struct Socket;
    std::unique_ptr<Socket> socket_;
    QTimer reconnectTimer_;
    QSet<QString> seenIds_;
    std::deque<QString> seenOrder_;
};

}  // namespace chatterino
