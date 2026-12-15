#include <QApplication>
#include <QFile>
#include <QFileInfo>
#include <QJsonDocument>
#include <QJsonObject>
#include <QLabel>
#include <QCheckBox>
#include <QLineEdit>
#include <QPushButton>
#include <QTimer>
#include <QVBoxLayout>
#include <QWidget>
#include <QWindow>
#include <memory>
#include <vector>

struct Pair {
    std::unique_ptr<QWidget> surface;
    std::unique_ptr<QWidget> witness;
    QLineEdit *entry = nullptr;
};
static Pair makePair(const QString &token, const QString &privateLabel) {
    Pair p;
    p.surface = std::make_unique<QWidget>();
    p.surface->setWindowTitle(QStringLiteral("Identical Qt window"));
    p.surface->setAccessibleName(QStringLiteral("Identical Qt window"));
    p.surface->setAccessibleIdentifier(token);
    p.surface->setFixedSize(540, 350);
    auto *layout = new QVBoxLayout(p.surface.get());
    auto *label = new QLabel(QStringLiteral("Identical content"), p.surface.get());
    label->setAccessibleName(privateLabel);
    layout->addWidget(label);
    auto *flag = new QCheckBox(QStringLiteral("Verification state"), p.surface.get());
    auto *press = new QPushButton(QStringLiteral("Toggle verification"), p.surface.get());
    press->setFocusPolicy(Qt::NoFocus);
    QObject::connect(press, &QPushButton::clicked, flag, [flag]{ flag->setChecked(!flag->isChecked()); });
    auto *entry = new QLineEdit(p.surface.get());
    p.entry = entry;
    entry->setAccessibleName(QStringLiteral("Disposable entry"));
    entry->setAccessibleIdentifier(QStringLiteral("jamesos.ax.single-line.v1"));
    if (qEnvironmentVariableIntValue("AXLINK_TEXT_FIXTURE") == 1) {
        entry->setText(token.endsWith(u'B') ? QStringLiteral("B🧪|sibling|Z")
                                           : QStringLiteral("A🧪|old|Z"));
    }
    // Independent readback for the disposable agent benchmark. Never journal
    // arbitrary widgets or the password field.
    if (qEnvironmentVariableIntValue("AXLINK_AGENT_FIXTURE") == 1) {
        const auto record = [token, flag, entry] {
            QFile f(QStringLiteral("events.jsonl"));
            if (f.open(QIODevice::Append)) {
                QJsonObject state{{"token", token}, {"checked", flag->isChecked()},
                                  {"value", entry->text()}, {"selection", entry->selectedText()}};
                f.write(QJsonDocument(state).toJson(QJsonDocument::Compact) + '\n');
            }
        };
        QObject::connect(flag, &QCheckBox::toggled, entry, record);
        QObject::connect(entry, &QLineEdit::textChanged, entry, record);
        QObject::connect(entry, &QLineEdit::selectionChanged, entry, record);
        record();
    }
    auto *unmarked = new QLineEdit(p.surface.get());
    auto *password = new QLineEdit(p.surface.get());
    password->setEchoMode(QLineEdit::Password);
    password->setText(QStringLiteral("private-fixture-value"));
    if (qEnvironmentVariableIntValue("AXLINK_TEXT_FIXTURE") == 1) {
        password->setAccessibleIdentifier(QStringLiteral("jamesos.ax.single-line.v1"));
    }
    for (QWidget *control : {static_cast<QWidget *>(press), static_cast<QWidget *>(flag),
                             static_cast<QWidget *>(entry), static_cast<QWidget *>(unmarked),
                             static_cast<QWidget *>(password)})
        layout->addWidget(control);
    p.surface->show();
    p.witness = std::make_unique<QWidget>();
    p.witness->setWindowTitle(QStringLiteral("Qt AX fixture witness ") + token);
    p.witness->winId();
    p.witness->windowHandle()->setTransientParent(p.surface->windowHandle());
    p.witness->resize(140, 90);
    p.witness->show();
    return p;
}
int main(int argc, char **argv) {
    QApplication app(argc, argv);
    app.setQuitOnLastWindowClosed(false);
    if (argc != 5) return 2;
    const QString control = QString::fromUtf8(argv[1]);
    const QString tokenA = QString::fromUtf8(argv[2]), tokenB = QString::fromUtf8(argv[3]);
    Pair a = makePair(tokenA, QStringLiteral("Owned AX alpha only"));
    Pair b = makePair(tokenB, QStringLiteral("Owned AX bravo only"));
    std::unique_ptr<QWidget> duplicate;
    QTimer timer;
    QObject::connect(&timer, &QTimer::timeout, [&] {
        QFile f(control);
        if (!f.open(QIODevice::ReadOnly)) return;
        const auto cmd = f.readAll().trimmed();
        f.close();
        f.remove();
        if (cmd == "duplicate") {
            duplicate = std::make_unique<QWidget>();
            duplicate->setWindowTitle(QStringLiteral("Unbound test window"));
            duplicate->setAccessibleIdentifier(tokenA);
            duplicate->resize(260, 180);
            duplicate->show();
        }
        if (cmd == "clear_duplicate") duplicate.reset();
        if (cmd == "hide_a") a.surface->hide();
        if (cmd == "show_a") a.surface->show();
        if (cmd == "close_a") { a.witness.reset(); a.surface.reset(); }
        if (cmd == "reopen_a")
            a = makePair(QString::fromUtf8(argv[4]), QStringLiteral("Owned AX alpha reopened"));
        if (cmd == "undo_a" && a.surface) {
            a.entry->undo();
            QFile proof(control + QStringLiteral(".undo"));
            if (proof.open(QIODevice::WriteOnly)) proof.write(a.entry->text().toUtf8());
        }
    });
    timer.start(100);
    return app.exec();
}
