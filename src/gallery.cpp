/*
DINIK Transitions: the "All effects" window.
The previews are pictures taken from the real effects (data/previews/NN.png, one sheet per effect).
*/

#include <obs-module.h>

#include <QAbstractButton>
#include <QApplication>
#include <QButtonGroup>
#include <QDialog>
#include <QElapsedTimer>
#include <QGridLayout>
#include <QHBoxLayout>
#include <QImage>
#include <QLabel>
#include <QPainter>
#include <QPushButton>
#include <QTimer>
#include <QVBoxLayout>

#include <array>
#include <functional>
#include <vector>

#include "gallery.h"

namespace {

constexpr int FRAMES = 24;     /* frames of one direction: A -> B, then as many B -> A */
constexpr int SHEET_COLS = 8;  /* frames in one row of the sheet */
constexpr int FRAME_W = 192;   /* size of one frame, pixels */
constexpr int FRAME_H = 108;
constexpr int TILE_W = 144;    /* size of the preview on screen */
constexpr int TILE_H = 81;
constexpr int COLUMNS = 5;
constexpr int STILL_FRAME = 9; /* what a resting tile shows: the effect half way, so it can be recognised */

struct Group {
	const char *key;
	int count;          /* 4 = has directions, 1 = no directions */
	int effects[4];     /* effect numbers: left, right, up, down */
};

const Group groups[] = {
	{"slide", 4, {0, 1, 2, 3}},   {"cube", 4, {6, 13, 14, 15}}, {"flip", 4, {11, 7, 8, 12}},
	{"fade", 1, {4}},             {"zoom", 1, {5}},             {"blur", 1, {9}},
	{"drop", 1, {10}},            {"glitch", 1, {16}},          {"pixels", 1, {17}},
	{"burn", 1, {18}},            {"tv", 1, {19}},              {"dust", 1, {20}},
	{"blinds", 1, {21}},          {"tiles", 1, {22}},           {"circle", 1, {23}},
	{"vortex", 1, {24}},          {"wave", 1, {25}},            {"glass", 1, {26}},
	{"spring", 1, {27}},
};
constexpr int GROUP_COUNT = static_cast<int>(sizeof(groups) / sizeof(groups[0]));

const char *const arrows[4] = {"\xE2\x86\x90", "\xE2\x86\x92", "\xE2\x86\x91", "\xE2\x86\x93"};

QString str(const char *key)
{
	return QString::fromUtf8(obs_module_text(key));
}

QString groupName(int group)
{
	const QByteArray key = QByteArray("DT.Fx.") + groups[group].key;
	return str(key.constData());
}

QImage loadSheet(int effect)
{
	const QByteArray name = QByteArray("previews/") + QByteArray::number(effect).rightJustified(2, '0') + ".png";
	char *path = obs_module_file(name.constData());
	QImage sheet;
	if (path) {
		sheet.load(QString::fromUtf8(path));
		bfree(path);
	}
	return sheet;
}

constexpr qint64 HOLD = 700;
constexpr qint64 MOVE = 1100;
constexpr qint64 START = HOLD - 100; /* a tile that wakes up begins to move almost at once */

/* Frame to show at a moment of the loop, like the preview in OBS: stay on A,
 * go to B, stay on B, go back to A. */
int frameAt(qint64 ms)
{
	const qint64 p = ms % (2 * (HOLD + MOVE));
	const qint64 half = p / (HOLD + MOVE); /* 0: A -> B, 1: B -> A */
	const qint64 q = p % (HOLD + MOVE) - HOLD;
	const double t = q <= 0 ? 0.0 : static_cast<double>(q) / MOVE;
	return static_cast<int>(half) * FRAMES + static_cast<int>(t * (FRAMES - 1) + 0.5);
}

/* One tile: the moving preview with the name under it. */
class Tile : public QAbstractButton {
public:
	Tile(const QString &name, QWidget *parent) : QAbstractButton(parent)
	{
		setText(name);
		setAccessibleName(name);
		setCheckable(true);
		setCursor(Qt::PointingHandCursor);
		setFocusPolicy(Qt::StrongFocus);
		setAttribute(Qt::WA_Hover); /* redraw when the mouse comes and goes */
		setFixedSize(TILE_W + 16, TILE_H + 34);
	}

	void setSheet(const QImage &image)
	{
		sheet = image;
		update();
	}

	/* Only the chosen tile and the one under the mouse move; the others rest. */
	void tick()
	{
		const bool active = isChecked() || underMouse();
		if (active && !running)
			clock.start(); /* every time from the beginning */
		running = active;
		const int value = active ? frameAt(clock.elapsed() + START) : STILL_FRAME;
		if (value == frame)
			return;
		frame = value;
		update();
	}

	std::function<void()> onDoubleClick;

protected:
	void paintEvent(QPaintEvent *) override
	{
		QPainter painter(this);
		painter.setRenderHint(QPainter::Antialiasing);
		painter.setRenderHint(QPainter::SmoothPixmapTransform);

		const bool active = isChecked();
		QColor border = active ? QColor(0x5c, 0x8c, 0xff)
				       : (underMouse() || hasFocus() ? QColor(0x8a, 0x8f, 0x9e) : QColor(0, 0, 0, 0));
		painter.setPen(QPen(border, 2));
		painter.setBrush(QColor(0x1d, 0x1f, 0x26));
		painter.drawRoundedRect(QRectF(1, 1, width() - 2, height() - 2), 6, 6);

		if (!sheet.isNull()) {
			const QRect source((frame % SHEET_COLS) * FRAME_W, (frame / SHEET_COLS) * FRAME_H, FRAME_W,
					   FRAME_H);
			painter.drawImage(QRect(8, 4, TILE_W, TILE_H), sheet, source);
		}

		painter.setPen(Qt::white);
		const QRect label(3, TILE_H + 6, width() - 6, 24);
		const QString shown = painter.fontMetrics().elidedText(text(), Qt::ElideRight, label.width());
		painter.drawText(label, Qt::AlignCenter, shown);
	}

	void mouseDoubleClickEvent(QMouseEvent *event) override
	{
		QAbstractButton::mouseDoubleClickEvent(event);
		if (onDoubleClick)
			onDoubleClick();
	}

private:
	QImage sheet;
	QElapsedTimer clock;
	bool running = false;
	int frame = STILL_FRAME;
};

class Gallery : public QDialog {
public:
	Gallery(int current, QWidget *parent) : QDialog(parent)
	{
		setWindowTitle(QString::fromUtf8("DINIK Transitions \xE2\x80\x94 ") + str("DT.Gallery.Title"));

		for (int g = 0; g < GROUP_COUNT; g++) {
			for (int d = 0; d < groups[g].count; d++) {
				if (groups[g].effects[d] == current) {
					selected = g;
					direction = d;
				}
			}
		}

		auto *layout = new QVBoxLayout(this);
		auto *grid = new QGridLayout();
		grid->setSpacing(6);
		/* two separate groups: otherwise checking a direction would uncheck the chosen tile */
		auto *tileGroup = new QButtonGroup(this);
		auto *directionGroup = new QButtonGroup(this);
		for (int g = 0; g < GROUP_COUNT; g++) {
			auto *tile = new Tile(groupName(g), this);
			tile->setToolTip(groupName(g));
			tileGroup->addButton(tile);
			tile->setChecked(g == selected);
			connect(tile, &QAbstractButton::clicked, this, [this, g]() { choose(g); });
			tile->onDoubleClick = [this, g]() {
				choose(g);
				accept();
			};
			grid->addWidget(tile, g / COLUMNS, g % COLUMNS);
			tiles.push_back(tile);
		}
		layout->addLayout(grid);

		auto *directionRow = new QHBoxLayout();
		directionLabel = new QLabel(str("DT.Gallery.Direction") + QStringLiteral(":"), this);
		directionRow->addWidget(directionLabel);
		for (int d = 0; d < 4; d++) {
			auto *button = new QPushButton(QString::fromUtf8(arrows[d]), this);
			button->setCheckable(true);
			directionGroup->addButton(button);
			button->setAutoDefault(false);
			button->setMinimumWidth(48);
			connect(button, &QPushButton::clicked, this, [this, d]() {
				direction = d;
				refresh();
			});
			directionRow->addWidget(button);
			directionButtons[d] = button;
		}
		directionRow->addStretch();
		/* keep the row height when there are no directions, so the window does not jump */
		directionRow->addStrut(directionButtons[0]->sizeHint().height());
		layout->addLayout(directionRow);

		auto *bottom = new QHBoxLayout();
		summary = new QLabel(this);
		bottom->addWidget(summary, 1);
		auto *ok = new QPushButton(str("DT.Gallery.Select"), this);
		ok->setDefault(true);
		connect(ok, &QPushButton::clicked, this, &QDialog::accept);
		bottom->addWidget(ok);
		auto *cancel = new QPushButton(str("DT.Gallery.Cancel"), this);
		cancel->setAutoDefault(false);
		connect(cancel, &QPushButton::clicked, this, &QDialog::reject);
		bottom->addWidget(cancel);
		layout->addLayout(bottom);

		refresh();
		tiles[selected]->setFocus();

		connect(&timer, &QTimer::timeout, this, [this]() {
			for (Tile *tile : tiles)
				tile->tick();
		});
		timer.start(30);
	}

	int effect() const
	{
		const Group &group = groups[selected];
		return group.effects[group.count > 1 ? direction : 0];
	}

private:
	void choose(int group)
	{
		selected = group;
		tiles[group]->setChecked(true);
		refresh();
	}

	/* Load the previews for the current direction and update the texts below the tiles. */
	void refresh()
	{
		for (int g = 0; g < GROUP_COUNT; g++) {
			const int number = groups[g].effects[groups[g].count > 1 ? direction : 0];
			if (number != shownEffect[g]) {
				tiles[g]->setSheet(loadSheet(number));
				shownEffect[g] = number;
			}
		}

		const bool directional = groups[selected].count > 1;
		directionLabel->setVisible(directional);
		for (int d = 0; d < 4; d++) {
			directionButtons[d]->setVisible(directional);
			directionButtons[d]->setChecked(d == direction);
		}

		QString name = groupName(selected);
		if (directional)
			name += QStringLiteral(" ") + QString::fromUtf8(arrows[direction]);
		summary->setText(str("DT.Gallery.Selected") + QStringLiteral(": ") + name);
	}

	std::vector<Tile *> tiles;
	std::array<QPushButton *, 4> directionButtons{};
	std::array<int, GROUP_COUNT> shownEffect = [] {
		std::array<int, GROUP_COUNT> none{};
		none.fill(-1);
		return none;
	}();
	QLabel *directionLabel = nullptr;
	QLabel *summary = nullptr;
	QTimer timer;
	int selected = 0;
	int direction = 0;
};

} // namespace

int dt_gallery_exec(int current)
{
	if (!qApp)
		return -1;
	QWidget *parent = QApplication::activeModalWidget();
	if (!parent)
		parent = QApplication::activeWindow();
	Gallery gallery(current, parent);
	return gallery.exec() == QDialog::Accepted ? gallery.effect() : -1;
}
