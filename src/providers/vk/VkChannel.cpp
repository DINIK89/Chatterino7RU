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
#include <algorithm>
#include <QJsonArray>
#include <QJsonDocument>
#include <QJsonObject>
#include <QJsonValue>
#include <QUrl>
#include <QUrlQuery>

#include <array>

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
    // palette taken from the VK Video Live web client
    static const std::array<const char *, 16> palette = {
        "#D66E34", "#B8AAFF", "#1D90FF", "#9961F9", "#59A840", "#E73629",
        "#DE6489", "#20BBA1", "#F8B301", "#0099BB", "#7BBEFF", "#E542FF",
        "#A36C59", "#8BA259", "#00A9FF", "#A20BFF",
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
    auto nested = obj.value("image"_L1);
    if (nested.isObject())
    {
        return imageUrl(nested.toObject());
    }
    return {};
}

MessagePtrMut buildChatMessage(VkChannel *channel, const QJsonObject &author,
                               const QJsonArray &parts, const QString &id,
                               const QJsonValue &createdAt)
{
    auto nick = author.value("nick"_L1).toString();
    if (nick.isEmpty())
    {
        nick = u"?"_s;
    }
    auto when = parseTime(createdAt);

    MessageBuilder builder;
    builder->platform = MessagePlatform::Vk;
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

    // badges (admin, subscription length, top gifter, ...)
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
    // roles (custom channel roles)
    for (const auto &r : author.value("roles"_L1).toArray())
    {
        auto o = r.toObject();
        auto url = imageUrl(o);
        if (url.isEmpty())
        {
            continue;
        }
        auto title = o.value("title"_L1).toString();
        if (title.isEmpty())
        {
            title = o.value("name"_L1).toString();
        }
        builder.emplace<BadgeElement>(
            makeImageEmote(title, url, u"VK Role"_s, 18),
            MessageElementFlag::BadgeChannelAuthority);
    }

    QColor color = nickColor(author.value("nickColor"_L1).toVariant().toInt());
    builder->usernameColor = color;
    builder.emplace<TextElement>(nick + ':',
                                 MessageElementFlags{
                                     MessageElementFlag::Username,
                                 },
                                 color, FontStyle::ChatMediumBold)
        ->setLink({Link::UserInfo, nick});

    QString messageText;
    bool donation = false;

    auto addSmile = [&](const QJsonObject &s) {
        auto name = s.value("baseName"_L1).toString();
        if (name.isEmpty())
        {
            name = s.value("fullName"_L1).toString();
        }
        if (name.isEmpty())
        {
            name = s.value("name"_L1).toString();
        }
        auto url = imageUrl(s);
        if (!messageText.isEmpty())
        {
            messageText.append(' ');
        }
        messageText.append(name);
        if (url.isEmpty())
        {
            builder.addWordFromUserMessage(u':' + name + u':');
            return;
        }
        builder.emplace<EmoteElement>(
            makeImageEmote(name, url, u"VK Emote"_s, 28),
            MessageElementFlag::Emote, builder.textColor());
    };
    auto addMention = [&](const QJsonObject &m) {
        auto name = m.value("nick"_L1).toString();
        if (name.isEmpty())
        {
            name = m.value("displayName"_L1).toString();
        }
        if (name.isEmpty())
        {
            return;
        }
        if (!messageText.isEmpty())
        {
            messageText.append(' ');
        }
        messageText.append(name);
        auto c = nickColor(m.value("nickColor"_L1).toVariant().toInt());
        builder.emplace<TextElement>(name, MessageElementFlag::Username, c,
                                     FontStyle::ChatMediumBold);
    };

    for (const auto &partVal : parts)
    {
        auto part = partVal.toObject();
        auto legacyType = part.value("type"_L1).toString();

        if (!legacyType.isEmpty())
        {
            // legacy "message" format
            if (legacyType == u"text")
            {
                if (part.value("donation"_L1).toBool())
                {
                    donation = true;
                }
                auto content = decodeContent(part.value("content"_L1).toString());
                if (!content.isEmpty())
                {
                    appendText(builder, messageText, content);
                }
            }
            else if (legacyType == u"smile")
            {
                addSmile(part);
            }
            else if (legacyType == u"mention")
            {
                addMention(part);
            }
            continue;
        }

        // "message_v8" format
        if (part.contains("text"_L1))
        {
            auto t = part.value("text"_L1).toObject();
            if (t.value("donation"_L1).toBool())
            {
                donation = true;
            }
            auto content = decodeContent(t.value("content"_L1).toString());
            if (!content.isEmpty())
            {
                appendText(builder, messageText, content);
            }
        }
        else if (part.contains("smile"_L1))
        {
            addSmile(part.value("smile"_L1).toObject());
        }
        else if (part.contains("mention"_L1))
        {
            addMention(part.value("mention"_L1).toObject());
        }
        else if (!part.isEmpty())
        {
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
    QObject::connect(&this->streamTimer_, &QTimer::timeout, [this] {
        this->refreshStreamData();
    });
}

QString VkChannel::userIdFor(const QString &nick) const
{
    return this->nickIds_.value(nick.toLower());
}

QStringList VkChannel::chatters() const
{
    return this->chatterNames_;
}

void VkChannel::noteChatter(const QString &nick, const QString &userID)
{
    if (nick.isEmpty())
    {
        return;
    }
    if (!userID.isEmpty() && userID != u"0")
    {
        this->nickIds_[nick.toLower()] = userID;
    }
    if (this->chatterSet_.contains(nick.toLower()))
    {
        return;
    }
    this->chatterSet_.insert(nick.toLower());
    this->chatterNames_.append(nick);
}

void VkChannel::moderate(const QString &action, const QString &nick,
                         int seconds)
{
    auto name = nick;
    if (name.startsWith('@'))
    {
        name = name.mid(1);
    }
    auto id = this->nickIds_.value(name.toLower());
    if (id.isEmpty() && name.startsWith(u"id:"))
    {
        id = name.mid(3);
    }
    if (id.isEmpty())
    {
        this->addSystemMessage(u"Can't find " % name %
                               u" in this chat (they have to write a "
                               u"message first).");
        return;
    }

    auto &auth = getApp()->getVkChatServer()->auth();
    auto token = auth.manualToken();
    if (token.isEmpty())
    {
        this->addSystemMessage(
            u"Moderation needs the site login: Settings -> Accounts -> Add "
            u"-> VK Video -> Log in via live.vkvideo.ru site."_s);
        return;
    }

    QUrl url(API_BASE + u"/v1/channel/"_s %
             QString::fromUtf8(QUrl::toPercentEncoding(this->getName())) %
             u"/public_video_stream/ban/stream/slot/default"_s);

    auto done = [weak = this->weakFromThis(), action, name](
                    bool ok, const NetworkResult &res) {
        auto self = weak.lock();
        if (!self)
        {
            return;
        }
        if (ok)
        {
            self->addSystemMessage(u"Done: " % action % u' ' % name % u'.');
            return;
        }
        auto desc = res.parseJson().value("error_description"_L1).toString();
        if (desc.isEmpty())
        {
            desc = res.formatError();
        }
        self->addSystemMessage(u"Failed to " % action % u' ' % name % u": " %
                               desc);
    };

    if (action == u"unban")
    {
        QUrlQuery q;
        q.addQueryItem(u"user_id"_s, id);
        q.addQueryItem(u"by_stream"_s, u"false"_s);
        url.setQuery(q);
        NetworkRequest(url, NetworkRequestType::Delete)
            .header("Authorization", u"Bearer " + token)
            .onSuccess([done](const NetworkResult &res) {
                done(true, res);
            })
            .onError([done](const NetworkResult &res) {
                done(false, res);
            })
            .execute();
        return;
    }

    // the site sends this request form-encoded
    QUrlQuery form;
    form.addQueryItem(u"user_id"_s, id);
    form.addQueryItem(u"by_stream"_s, u"false"_s);
    if (action == u"ban")
    {
        form.addQueryItem(u"is_permanent"_s, u"true"_s);
        form.addQueryItem(u"clean_messages"_s, u"true"_s);
    }
    else
    {
        form.addQueryItem(u"is_permanent"_s, u"false"_s);
        // the site only offers 10 minutes / 1 hour
        form.addQueryItem(u"period"_s,
                          QString::number(seconds <= 600 ? 600 : 3600));
    }
    NetworkRequest(url, NetworkRequestType::Put)
        .header("Authorization", u"Bearer " + token)
        .header("Content-Type", "application/x-www-form-urlencoded")
        .payload(form.query(QUrl::FullyEncoded).toUtf8())
        .onSuccess([done](const NetworkResult &res) {
            done(true, res);
        })
        .onError([done](const NetworkResult &res) {
            done(false, res);
        })
        .execute();
}

void VkChannel::loadHistory()
{
    NetworkRequest(QUrl(API_BASE + u"/v8/channel/"_s %
                        QString::fromUtf8(
                            QUrl::toPercentEncoding(this->getName())) %
                        u"/slot/default/chat/messages?limit=100"_s))
        .onSuccess([weak = this->weakFromThis()](const NetworkResult &res) {
            auto self = weak.lock();
            if (!self)
            {
                return;
            }
            auto root = res.parseJson();
            auto messages = root.value("data"_L1)
                                .toObject()
                                .value("chatMessages"_L1)
                                .toArray();
            auto refs = root.value("refs"_L1).toObject();
            auto users = refs.value("users"_L1).toObject();
            auto badges = refs.value("badges"_L1).toObject();
            auto roles = refs.value("channelRoles"_L1).toObject();
            auto smiles = refs.value("smiles"_L1).toObject();

            std::vector<std::pair<qint64, QJsonObject>> sorted;
            for (const auto &m : messages)
            {
                auto o = m.toObject();
                sorted.emplace_back(
                    o.value("id"_L1).toString().toLongLong(), o);
            }
            std::sort(sorted.begin(), sorted.end(),
                      [](const auto &a, const auto &b) {
                          return a.first < b.first;
                      });

            std::vector<MessagePtr> out;
            for (const auto &[numId, msg] : sorted)
            {
                if (msg.value("flags"_L1).toObject().value("isDeleted"_L1).toBool())
                {
                    continue;
                }
                auto id = msg.value("id"_L1).toString();
                if (!self->markSeen(id))
                {
                    continue;
                }

                // author in the same shape as the live "message_v8" push
                auto authorId = msg.value("authorId"_L1).toString();
                auto user = users.value(authorId).toObject();
                QJsonObject author{
                    {"id"_L1, authorId.toLongLong()},
                    {"nick"_L1, user.value("nick"_L1)},
                    {"nickColor"_L1, user.value("nickColor"_L1)},
                };
                QJsonArray badgeList;
                for (const auto &b : user.value("badgeIds"_L1).toArray())
                {
                    auto badge = badges.value(b.toString());
                    if (badge.isObject())
                    {
                        badgeList.append(badge);
                    }
                }
                author.insert("badges"_L1, badgeList);
                QJsonArray roleList;
                for (const auto &r : user.value("roleIds"_L1).toArray())
                {
                    auto role = roles.value(r.toString());
                    if (role.isObject())
                    {
                        roleList.append(role);
                    }
                }
                author.insert("roles"_L1, roleList);

                // parts in the same shape as the live push
                QJsonArray parts;
                for (const auto &p : msg.value("textData"_L1).toArray())
                {
                    auto po = p.toObject();
                    if (po.contains("mediaDataText"_L1))
                    {
                        parts.append(QJsonObject{
                            {"text"_L1, po.value("mediaDataText"_L1)}});
                    }
                    else if (po.contains("mediaDataSmile"_L1))
                    {
                        auto sid = po.value("mediaDataSmile"_L1)
                                       .toObject()
                                       .value("smileId"_L1)
                                       .toString();
                        parts.append(QJsonObject{
                            {"smile"_L1, smiles.value(sid)}});
                    }
                    else if (po.contains("mediaDataMention"_L1))
                    {
                        auto uid = po.value("mediaDataMention"_L1)
                                       .toObject()
                                       .value("userId"_L1)
                                       .toVariant()
                                       .toString();
                        parts.append(QJsonObject{
                            {"mention"_L1, users.value(uid)}});
                    }
                    else if (po.contains("mediaDataLink"_L1))
                    {
                        auto link = po.value("mediaDataLink"_L1).toObject();
                        auto text = link.value("content"_L1).toString();
                        if (text.isEmpty())
                        {
                            text = link.value("url"_L1).toString();
                        }
                        QJsonObject t{
                            {"content"_L1,
                             QString::fromUtf8(
                                 QJsonDocument(QJsonArray{text,
                                                          u"unstyled"_s,
                                                          QJsonArray{}})
                                     .toJson(QJsonDocument::Compact))},
                        };
                        parts.append(QJsonObject{{"text"_L1, t}});
                    }
                }

                auto built = buildChatMessage(self.get(), author, parts, id,
                                              msg.value("createdAt"_L1));
                if (built)
                {
                    built->flags.set(MessageFlag::RecentMessage);
                    self->noteChatter(built->displayName, built->userID);
                    out.emplace_back(built);
                }
            }
            if (!out.empty())
            {
                self->addMessagesAtStart(out);
            }
        })
        .execute();
}

void VkChannel::refreshStreamData()
{
    NetworkRequest(QUrl(API_BASE + u"/v1/blog/"_s +
                        QString::fromUtf8(
                            QUrl::toPercentEncoding(this->getName())) +
                        u"/public_video_stream"_s))
        .onSuccess([weak = this->weakFromThis()](const NetworkResult &res) {
            auto self = weak.lock();
            if (!self)
            {
                return;
            }
            auto root = res.parseJson();
            StreamData d;
            d.isLive = !root.value("id"_L1).toString().isEmpty() &&
                       root.value("isOnline"_L1).toBool(true);
            d.title = root.value("title"_L1).toString();
            d.viewerCount = static_cast<quint64>(
                root.value("counters"_L1)
                    .toObject()
                    .value("viewers"_L1)
                    .toVariant()
                    .toLongLong());
            self->streamData_ = d;
            self->streamDataChanged.invoke();
        })
        .onError([weak = this->weakFromThis()](const NetworkResult &) {
            auto self = weak.lock();
            if (!self)
            {
                return;
            }
            self->streamData_ = StreamData{};
            self->streamDataChanged.invoke();
        })
        .execute();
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
    this->loadHistory();
    this->refreshStreamData();
    this->streamTimer_.start(60000);
}

bool VkChannel::hasModRights() const
{
    return !getApp()->getVkChatServer()->auth().manualToken().isEmpty();
}

void VkChannel::deleteMessage(const QString &messageID)
{
    auto token = getApp()->getVkChatServer()->auth().manualToken();
    if (token.isEmpty())
    {
        this->addSystemMessage(
            u"Moderation needs the site login: Settings -> Accounts -> Add "
            u"-> VK Video -> Log in via live.vkvideo.ru site."_s);
        return;
    }
    NetworkRequest(QUrl(API_BASE + u"/v8/channel/"_s %
                        QString::fromUtf8(
                            QUrl::toPercentEncoding(this->getName())) %
                        u"/manage/chat/message/"_s %
                        QString::fromUtf8(
                            QUrl::toPercentEncoding(messageID))),
                   NetworkRequestType::Delete)
        .header("Authorization", u"Bearer " + token)
        .onError([weak = this->weakFromThis()](const NetworkResult &res) {
            if (auto self = weak.lock())
            {
                self->addSystemMessage(u"Failed to delete message: " %
                                       res.formatError());
            }
        })
        .execute();
}

bool VkChannel::canSendMessage() const
{
    return true;
}

bool VkChannel::isWritable() const
{
    return true;
}

void VkChannel::sendMessage(const QString &message)
{
    auto text = message.trimmed();
    if (text.isEmpty())
    {
        return;
    }

    auto &auth = getApp()->getVkChatServer()->auth();
    if (!auth.isLoggedIn())
    {
        this->addSystemMessage(
            u"You are not logged in to VK Video. Open Change channel -> "
            u"VK Video tab and press \"Log in\"."_s);
        return;
    }

    if (!auth.manualToken().isEmpty())
    {
        this->sendViaSite(text, auth.manualToken());
        return;
    }

    // we need the id of the current stream to post a message
    NetworkRequest(QUrl(API_BASE + u"/v1/blog/"_s +
                        QString::fromUtf8(QUrl::toPercentEncoding(
                            this->getName())) +
                        u"/public_video_stream"_s))
        .onSuccess([weak = this->weakFromThis(), text](const NetworkResult &res) {
            auto self = weak.lock();
            if (!self)
            {
                return;
            }
            auto root = res.parseJson();
            auto streamID = root.value("id"_L1).toString();
            if (streamID.isEmpty() || !root.value("isOnline"_L1).toBool(true))
            {
                self->addSystemMessage(
                    u"The channel is offline, can't send a message."_s);
                return;
            }
            self->postMessage(text, streamID);
        })
        .onError([weak = this->weakFromThis()](const NetworkResult &res) {
            if (auto self = weak.lock())
            {
                self->addSystemMessage(
                    u"Can't send: channel is offline or unavailable (" %
                    res.formatError() % u")."_s);
            }
        })
        .execute();
}

void VkChannel::sendViaSite(const QString &text, const QString &token)
{
    // same request the vkvideo.live website makes
    QJsonObject textPart{
        {"type"_L1, u"text"_s},
        {"content"_L1,
         QString::fromUtf8(QJsonDocument(QJsonArray{
                                             text, u"unstyled"_s,
                                             QJsonArray{}})
                               .toJson(QJsonDocument::Compact))},
        {"modificator"_L1, QString()},
        {"donation"_L1, false},
    };
    QJsonObject endPart{
        {"type"_L1, u"text"_s},
        {"content"_L1, QString()},
        {"modificator"_L1, u"BLOCK_END"_s},
        {"donation"_L1, false},
    };
    QJsonObject body{
        {"data"_L1,
         QJsonArray{QJsonObject{{"mediaDataText"_L1, textPart}},
                    QJsonObject{{"mediaDataText"_L1, endPart}}}},
        {"isGreetingMessage"_L1, false},
    };

    NetworkRequest(QUrl(u"https://api.live.vkvideo.ru/v8/channel/"_s %
                        QString::fromUtf8(
                            QUrl::toPercentEncoding(this->getName())) %
                        u"/slot/default/chat/message"_s),
                   NetworkRequestType::Post)
        .header("Authorization", u"Bearer " + token)
        .header("Origin", "https://live.vkvideo.ru")
        .json(body)
        .onError([weak = this->weakFromThis()](const NetworkResult &res) {
            auto self = weak.lock();
            if (!self)
            {
                return;
            }
            auto desc =
                res.parseJson().value("error_description"_L1).toString();
            if (desc.isEmpty())
            {
                desc = res.formatError();
            }
            if (res.status() == 401 || res.status() == 403)
            {
                desc += u" (token expired? paste a new one in Change "
                        u"channel -> VK Video)"_s;
            }
            self->addSystemMessage(u"Message was not sent: " + desc);
        })
        .execute();
}

void VkChannel::postMessage(const QString &text, const QString &streamID)
{
    auto &auth = getApp()->getVkChatServer()->auth();
    auth.withToken([weak = this->weakFromThis(), text,
                    streamID](std::optional<QString> token) {
        auto self = weak.lock();
        if (!self)
        {
            return;
        }
        if (!token)
        {
            self->addSystemMessage(
                u"VK login expired. Log in again (Change channel -> VK Video)."_s);
            return;
        }

        QUrl url(u"https://apidev.live.vkvideo.ru/v1/chat/message/send"_s);
        QUrlQuery q;
        q.addQueryItem(u"channel_url"_s, self->getName());
        q.addQueryItem(u"stream_id"_s, streamID);
        url.setQuery(q);

        QJsonObject body{
            {"parts"_L1,
             QJsonArray{QJsonObject{
                 {"text"_L1, QJsonObject{{"content"_L1, text}}},
             }}},
        };

        NetworkRequest(url, NetworkRequestType::Post)
            .header("Authorization", u"Bearer " + *token)
            .json(body)
            .onError([weak](const NetworkResult &res) {
                auto self = weak.lock();
                if (!self)
                {
                    return;
                }
                auto desc =
                    res.parseJson().value("error_description"_L1).toString();
                if (desc.isEmpty())
                {
                    desc = res.formatError();
                }
                self->addSystemMessage(u"Message was not sent: " + desc);
            })
            .execute();
    });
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

bool VkChannel::markSeen(const QString &id)
{
    if (id.isEmpty())
    {
        return true;
    }
    if (this->seenIds_.contains(id))
    {
        return false;
    }
    this->seenIds_.insert(id);
    this->seenOrder_.push_back(id);
    while (this->seenOrder_.size() > 1000)
    {
        this->seenIds_.remove(this->seenOrder_.front());
        this->seenOrder_.pop_front();
    }
    return true;
}

void VkChannel::handlePush(const QJsonObject &push)
{
    auto pub = push.value("pub"_L1).toObject();
    auto data = pub.value("data"_L1).toObject();
    auto type = data.value("type"_L1).toString();

    if (type == u"message_v8")
    {
        auto inner = data.contains("data"_L1) ? data.value("data"_L1).toObject()
                                              : data;
        auto msg = inner.value("chatMessageSend"_L1)
                       .toObject()
                       .value("message"_L1)
                       .toObject();
        if (msg.isEmpty())
        {
            return;
        }
        auto id = QString::number(msg.value("id"_L1).toVariant().toLongLong());
        if (!this->markSeen(id))
        {
            return;
        }
        auto built = buildChatMessage(
            this, msg.value("author"_L1).toObject(),
            msg.value("textData"_L1).toArray(), id, msg.value("createdAt"_L1));
        if (built)
        {
            this->noteChatter(built->displayName, built->userID);
            this->addMessage(built, MessageContext::Original);
        }
        return;
    }

    if (type == u"message")
    {
        // The legacy format is the only one used for chat bot messages
        // (subscriptions etc.). Regular messages come in both formats; wait
        // a moment so the richer v8 one (full smile data) wins.
        auto msg = data.value("data"_L1).toObject();
        if (msg.isEmpty())
        {
            return;
        }
        QTimer::singleShot(700, [weak = this->weakFromThis(), msg] {
            auto self = weak.lock();
            if (!self)
            {
                return;
            }
            auto id =
                QString::number(msg.value("id"_L1).toVariant().toLongLong());
            if (!self->markSeen(id))
            {
                return;
            }
            auto author = msg.value("author"_L1).toObject();
            if (author.value("nick"_L1).toString().isEmpty())
            {
                author = msg.value("user"_L1).toObject();
            }
            auto built = buildChatMessage(self.get(), author,
                                          msg.value("data"_L1).toArray(), id,
                                          msg.value("createdAt"_L1));
            if (built)
            {
                self->noteChatter(built->displayName, built->userID);
                self->addMessage(built, MessageContext::Original);
            }
        });
    }
}

}  // namespace chatterino
