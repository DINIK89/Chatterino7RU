// SPDX-License-Identifier: MIT

#include "providers/vk/VkChannel.hpp"

#include "Application.hpp"
#include "common/network/NetworkRequest.hpp"
#include "common/network/NetworkResult.hpp"
#include "common/QLogging.hpp"
#include "common/websockets/WebSocketPool.hpp"
#include "controllers/emotes/EmoteController.hpp"
#include "messages/Emote.hpp"
#include "messages/Image.hpp"
#include "messages/Message.hpp"
#include "messages/MessageBuilder.hpp"
#include "messages/MessageElement.hpp"
#include "providers/bttv/BttvEmotes.hpp"
#include "providers/emoji/Emojis.hpp"
#include "providers/ffz/FfzEmotes.hpp"
#include "providers/seventv/SeventvEmotes.hpp"
#include "providers/vk/VkChatServer.hpp"
#include "singletons/Fonts.hpp"
#include "util/PostToThread.hpp"
#include "util/Variant.hpp"

#include <QColor>
#include <QDateTime>
#include <QJsonArray>
#include <QJsonDocument>
#include <QJsonObject>
#include <QJsonValue>
#include <QUrl>

#include <unordered_map>

using namespace Qt::Literals;

namespace chatterino {

namespace {

const QString WS_URL = u"wss://pubsub.live.vkvideo.ru/connection/websocket"
                       u"?cf_protocol_version=v2"_s;
const QString API_BASE = u"https://api.live.vkvideo.ru"_s;
constexpr uint64_t SUB_ID = 2;

struct VkListener : public WebSocketListener {
    VkListener(std::weak_ptr<VkChannel> channel, uint64_t generation)
        : channel(std::move(channel))
        , generation(generation)
    {
    }

    void onOpen() override
    {
        runInGuiThread([ch = this->channel, gen = this->generation] {
            if (auto sp = ch.lock())
            {
                sp->onWsOpen(gen);
            }
        });
    }

    void onTextMessage(QByteArray data) override
    {
        runInGuiThread(
            [ch = this->channel, gen = this->generation, data = std::move(data)] {
                if (auto sp = ch.lock())
                {
                    sp->onWsText(gen, data);
                }
            });
    }

    void onBinaryMessage(QByteArray data) override
    {
        this->onTextMessage(std::move(data));
    }

    void onClose(std::unique_ptr<WebSocketListener> /* self */) override
    {
        runInGuiThread([ch = this->channel, gen = this->generation] {
            if (auto sp = ch.lock())
            {
                sp->onWsClosed(gen);
            }
        });
    }

    std::weak_ptr<VkChannel> channel;
    uint64_t generation;
};

QColor nickColor(int index)
{
    // The site picks the nick color from a fixed palette by index.
    static const std::array<const char *, 16> palette = {
        "#e6194b", "#3cb44b", "#ffa800", "#4363d8", "#f58231", "#911eb4",
        "#42d4f4", "#f032e6", "#bfef45", "#fabed4", "#469990", "#dcbeff",
        "#9a6324", "#fffac8", "#aaffc3", "#ff8a8a",
    };
    if (index < 0)
    {
        index = -index;
    }
    return QColor::fromString(
        QLatin1StringView(palette[static_cast<size_t>(index) % palette.size()]));
}

EmotePtr makeImageEmote(const QString &name, const QString &url,
                        const QString &tooltipKind, int baseSize)
{
    static std::unordered_map<QString, EmotePtr> cache;
    auto key = tooltipKind % u"|" % url;
    auto it = cache.find(key);
    if (it != cache.end())
    {
        return it->second;
    }
    auto emote = std::make_shared<const Emote>(Emote{
        .name = {name},
        .images = ImageSet(Image::fromAutoscaledUrl({url}, baseSize)),
        .tooltip = {name.toHtmlEscaped() % u"<br>" % tooltipKind},
    });
    cache.emplace(key, emote);
    return emote;
}

EmotePtr lookupThirdParty(const QString &word)
{
    EmoteName name{word};
    if (auto e = getApp()->getFfzEmotes()->emote(name))
    {
        return *e;
    }
    if (auto e = getApp()->getBttvEmotes()->emote(name))
    {
        return *e;
    }
    if (auto e = getApp()->getSeventvEmotes()->globalEmote(name))
    {
        return *e;
    }
    return nullptr;
}

void appendWord(MessageBuilder &builder, QStringView word)
{
    auto emote = lookupThirdParty(word.toString());
    if (emote)
    {
        builder.appendEmote(emote);
        return;
    }
    builder.addWordFromUserMessage(word);
}

void appendText(MessageBuilder &builder, QString &messageText,
                const QString &text)
{
    for (auto word : QStringView(text).tokenize(u' ', Qt::SkipEmptyParts))
    {
        if (!messageText.isEmpty())
        {
            messageText.append(' ');
        }
        messageText.append(word);

        for (const auto &variant :
             getApp()->getEmotes()->getEmojis()->parse(word))
        {
            std::visit(variant::Overloaded{
                           [&](const EmotePtr &emote) {
                               builder.emplace<EmoteElement>(
                                   emote, MessageElementFlag::EmojiAll);
                           },
                           [&](QStringView text) {
                               appendWord(builder, text);
                           },
                       },
                       variant);
        }
    }
}

/// `content` is a JSON-encoded array like `["text","unstyled",[]]`
QString decodeContent(const QString &content)
{
    auto doc = QJsonDocument::fromJson(content.toUtf8());
    if (doc.isArray() && !doc.array().isEmpty() &&
        doc.array().first().isString())
    {
        return doc.array().first().toString();
    }
    return content;
}

QDateTime parseTime(const QJsonValue &v)
{
    if (v.isString())
    {
        auto dt = QDateTime::fromString(v.toString(), Qt::ISODate);
        if (dt.isValid())
        {
            return dt.toLocalTime();
        }
        bool ok = false;
        auto n = v.toString().toLongLong(&ok);
        if (ok)
        {
            return QDateTime::fromSecsSinceEpoch(n);
        }
    }
    else if (v.isDouble())
    {
        auto n = static_cast<qint64>(v.toDouble());
        // seconds vs. milliseconds
        return n > 100000000000LL ? QDateTime::fromMSecsSinceEpoch(n)
                                  : QDateTime::fromSecsSinceEpoch(n);
    }
    return QDateTime::currentDateTime();
}

QString imageUrl(const QJsonObject &obj)
{
    for (auto key : {"mediumUrl", "smallUrl", "largeUrl", "url"})
    {
        auto v = obj.value(QLatin1StringView(key)).toString();
        if (!v.isEmpty())
        {
            return v;
        }
    }
    return {};
}

MessagePtrMut buildChatMessage(VkChannel *channel, const QJsonObject &msg)
{
    auto author = msg.value("author"_L1).toObject();
    auto nick = author.value("nick"_L1).toString();
    if (nick.isEmpty())
    {
        nick = u"?"_s;
    }
    auto id = QString::number(msg.value("id"_L1).toVariant().toLongLong());
    auto when = parseTime(msg.value("createdAt"_L1));

    MessageBuilder builder;
    builder->channelName = channel->getName();
    builder->id = id;
    builder->timestamp = when;
    builder->displayName = nick;
    builder->loginName = nick.toLower();
    builder->userID =
        QString::number(author.value("id"_L1).toVariant().toLongLong());

    builder.emplace<TextElement>(u'#' + channel->getName(),
                                 MessageElementFlag::ChannelName,
                                 MessageColor::System);
    builder.emplace<TimestampElement>(when.time());

    // badges
    for (const auto &b : author.value("badges"_L1).toArray())
    {
        auto o = b.toObject();
        auto url = imageUrl(o);
        if (url.isEmpty())
        {
            continue;
        }
        auto name = o.value("name"_L1).toString();
        builder.emplace<BadgeElement>(
            makeImageEmote(name, url, u"VK Badge"_s, 18),
            MessageElementFlag::BadgeVanity);
    }
    // roles (moderator, owner, ...)
    for (const auto &r : author.value("roles"_L1).toArray())
    {
        auto o = r.toObject();
        auto url = imageUrl(o.value("image"_L1).toObject());
        if (url.isEmpty())
        {
            continue;
        }
        auto title = o.value("title"_L1).toString();
        builder.emplace<BadgeElement>(
            makeImageEmote(title, url, u"VK Role"_s, 18),
            MessageElementFlag::BadgeChannelAuthority);
    }

    QColor color = nickColor(author.value("nickColor"_L1).toInt());
    builder->usernameColor = color;
    builder.emplace<TextElement>(nick + ':',
                                 MessageElementFlags{
                                     MessageElementFlag::Username,
                                 },
                                 color, FontStyle::ChatMediumBold)
        ->setLink({Link::UserInfo, nick});

    QString messageText;
    bool donation = false;
    for (const auto &partVal : msg.value("textData"_L1).toArray())
    {
        auto part = partVal.toObject();
        if (part.contains("text"_L1))
        {
            auto t = part.value("text"_L1).toObject();
            if (t.value("donation"_L1).toBool())
            {
                donation = true;
            }
            appendText(builder, messageText,
                       decodeContent(t.value("content"_L1).toString()));
        }
        else if (part.contains("smile"_L1))
        {
            auto s = part.value("smile"_L1).toObject();
            auto name = s.value("baseName"_L1).toString();
            if (name.isEmpty())
            {
                name = s.value("fullName"_L1).toString();
            }
            auto url = imageUrl(s);
            if (url.isEmpty())
            {
                continue;
            }
            if (!messageText.isEmpty())
            {
                messageText.append(' ');
            }
            messageText.append(name);
            builder.emplace<EmoteElement>(
                makeImageEmote(name, url, u"VK Emote"_s, 28),
                MessageElementFlag::Emote, builder.textColor());
        }
        else if (!part.isEmpty())
        {
            // mentions, links, ...: take any "content"/"text"/"nick" we find
            auto inner = part.begin().value().toObject();
            QString text = inner.value("content"_L1).toString();
            if (text.isEmpty())
            {
                text = inner.value("text"_L1).toString();
            }
            if (text.isEmpty())
            {
                text = inner.value("nick"_L1).toString();
            }
            if (!text.isEmpty())
            {
                appendText(builder, messageText, decodeContent(text));
            }
        }
    }

    if (donation)
    {
        builder->flags.set(MessageFlag::Highlighted);
        builder->highlightColor =
            std::make_shared<QColor>(QColor::fromString("#80e6a800"));
    }

    builder->messageText = messageText;
    builder->searchText = builder->loginName % u' ' % nick % u": " % messageText;
    return builder.release();
}

}  // namespace

struct VkChannel::Socket {
    WebSocketHandle handle;
};

VkChannel::VkChannel(const QString &name)
    : Channel(name.toLower(), Type::VkVideo)
    , displayName_(name)
{
    this->reconnectTimer_.setSingleShot(true);
    QObject::connect(&this->reconnectTimer_, &QTimer::timeout, [this] {
        this->resolveChannel();
    });
}

VkChannel::~VkChannel()
{
    this->stopped_ = true;
    if (this->socket_)
    {
        this->socket_->handle.close();
    }
}

std::shared_ptr<VkChannel> VkChannel::sharedFromThis()
{
    return std::static_pointer_cast<VkChannel>(this->shared_from_this());
}

std::weak_ptr<VkChannel> VkChannel::weakFromThis()
{
    return this->sharedFromThis();
}

void VkChannel::initialize()
{
    this->addSystemMessage(u"Connecting to VK Video Live chat..."_s);
    this->resolveChannel();
}

bool VkChannel::canSendMessage() const
{
    return false;
}

void VkChannel::sendMessage(const QString & /* message */)
{
    this->addSystemMessage(
        u"Sending messages to VK Video Live is not supported yet."_s);
}

bool VkChannel::canReconnect() const
{
    return true;
}

void VkChannel::reconnect()
{
    this->generation_++;
    if (this->socket_)
    {
        this->socket_->handle.close();
        this->socket_.reset();
    }
    this->connecting_ = false;
    this->resolveChannel();
}

void VkChannel::resolveChannel()
{
    if (this->stopped_ || this->connecting_)
    {
        return;
    }
    this->connecting_ = true;

    if (this->ownerID_ != 0)
    {
        this->fetchTokenAndConnect();
        return;
    }

    const QUrl blogUrl(API_BASE + u"/v1/blog/"_s +
                       QString::fromUtf8(
                           QUrl::toPercentEncoding(this->getName())));
    NetworkRequest(blogUrl)
        .onSuccess([weak = this->weakFromThis()](const NetworkResult &res) {
            auto self = weak.lock();
            if (!self)
            {
                return;
            }
            auto root = res.parseJson();
            auto owner = root.value("owner"_L1).toObject();
            auto id = owner.value("id"_L1).toVariant().toULongLong();
            if (id == 0)
            {
                self->connecting_ = false;
                self->addSystemMessage(
                    u"VK Video Live channel not found."_s);
                return;
            }
            self->ownerID_ = id;
            auto nick = owner.value("nick"_L1).toString();
            if (!nick.isEmpty())
            {
                self->displayName_ = nick;
                self->displayNameChanged.invoke();
            }
            self->fetchTokenAndConnect();
        })
        .onError([weak = this->weakFromThis()](const NetworkResult &res) {
            auto self = weak.lock();
            if (!self)
            {
                return;
            }
            self->connecting_ = false;
            qCWarning(chatterinoVk) << "Failed to resolve channel:" << res.formatError();
            self->addSystemMessage(u"Could not find this VK Video Live channel (" %
                                   res.formatError() % u")."_s);
        })
        .execute();
}

void VkChannel::fetchTokenAndConnect()
{
    NetworkRequest(API_BASE + u"/v1/ws/connect"_s)
        .onSuccess([weak = this->weakFromThis()](const NetworkResult &res) {
            auto self = weak.lock();
            if (!self)
            {
                return;
            }
            auto token = res.parseJson().value("token"_L1).toString();
            if (token.isEmpty())
            {
                self->connecting_ = false;
                self->scheduleReconnect();
                return;
            }
            self->openSocket(token);
        })
        .onError([weak = this->weakFromThis()](const NetworkResult &res) {
            auto self = weak.lock();
            if (!self)
            {
                return;
            }
            self->connecting_ = false;
            qCWarning(chatterinoVk) << "Failed to get ws token:" << res.formatError();
            self->scheduleReconnect();
        })
        .execute();
}

void VkChannel::openSocket(const QString &token)
{
    this->token_ = token;
    auto gen = ++this->generation_;
    auto *server = getApp()->getVkChatServer();
    this->socket_ = std::make_unique<Socket>();
    this->socket_->handle = server->pool().createSocket(
        WebSocketOptions{
            .url = QUrl(WS_URL),
            .headers = {{"Origin", "https://live.vkvideo.ru"}},
        },
        std::make_unique<VkListener>(this->weakFromThis(), gen));
}

void VkChannel::scheduleReconnect()
{
    if (this->stopped_)
    {
        return;
    }
    this->reconnectTimer_.start(5000);
}

void VkChannel::onWsOpen(uint64_t generation)
{
    if (generation != this->generation_ || !this->socket_)
    {
        return;
    }
    QJsonObject connect{
        {"id"_L1, 1},
        {"connect"_L1, QJsonObject{{"token"_L1, this->token_}, {"name"_L1, "js"_L1}}},
    };
    QJsonObject subscribe{
        {"id"_L1, static_cast<int>(SUB_ID)},
        {"subscribe"_L1,
         QJsonObject{{"channel"_L1, QString(u"channel-chat:"_s +
                                     QString::number(this->ownerID_))}}},
    };
    QByteArray data = QJsonDocument(connect).toJson(QJsonDocument::Compact);
    data.append('\n');
    data.append(QJsonDocument(subscribe).toJson(QJsonDocument::Compact));
    this->socket_->handle.sendText(data);
}

void VkChannel::onWsText(uint64_t generation, const QByteArray &data)
{
    if (generation != this->generation_)
    {
        return;
    }
    for (const auto &line : data.split('\n'))
    {
        if (!line.trimmed().isEmpty())
        {
            this->handleFrame(line);
        }
    }
}

void VkChannel::onWsClosed(uint64_t generation)
{
    if (generation != this->generation_)
    {
        return;
    }
    this->connecting_ = false;
    this->socket_.reset();
    qCDebug(chatterinoVk) << "Socket closed, reconnecting";
    this->scheduleReconnect();
}

void VkChannel::handleFrame(const QByteArray &frame)
{
    auto doc = QJsonDocument::fromJson(frame);
    if (!doc.isObject())
    {
        return;
    }
    auto root = doc.object();
    if (root.isEmpty())
    {
        // server ping -> pong
        if (this->socket_)
        {
            this->socket_->handle.sendText("{}"_ba);
        }
        return;
    }

    if (root.contains("push"_L1))
    {
        this->handlePush(root.value("push"_L1).toObject());
        return;
    }

    auto id = root.value("id"_L1).toInt();
    if (root.contains("error"_L1))
    {
        auto err = root.value("error"_L1).toObject();
        qCWarning(chatterinoVk) << "Error reply id" << id << frame;
        this->connecting_ = false;
        this->addSystemMessage(u"VK chat error: " %
                               err.value("message"_L1).toString());
        return;
    }
    if (root.contains("connect"_L1))
    {
        this->connecting_ = false;
    }
    if (id == static_cast<int>(SUB_ID) && root.contains("subscribe"_L1))
    {
        this->addSystemMessage(u"Connected to VK Video Live chat of " %
                               this->displayName_ % u".");
    }
}

void VkChannel::handlePush(const QJsonObject &push)
{
    auto pub = push.value("pub"_L1).toObject();
    auto data = pub.value("data"_L1).toObject();
    auto type = data.value("type"_L1).toString();
    if (type != u"message_v8")
    {
        // "message" is the legacy duplicate; other types are not handled yet
        return;
    }

    auto inner = data.contains("data"_L1) ? data.value("data"_L1).toObject()
                                          : data;
    auto msg = inner.value("chatMessageSend"_L1).toObject()
                   .value("message"_L1).toObject();
    if (msg.isEmpty())
    {
        return;
    }

    auto built = buildChatMessage(this, msg);
    if (built)
    {
        this->addMessage(built, MessageContext::Original);
    }
}

}  // namespace chatterino
