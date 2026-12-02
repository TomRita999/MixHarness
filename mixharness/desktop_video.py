from pathlib import Path

from PySide6.QtCore import QBuffer, QIODevice, QSignalBlocker, Qt, QUrl
from PySide6.QtGui import QActionGroup
from PySide6.QtMultimedia import QAudioOutput, QMediaPlayer
from PySide6.QtMultimediaWidgets import QVideoWidget
from PySide6.QtWidgets import (
    QDialog,
    QHBoxLayout,
    QLabel,
    QMenu,
    QPushButton,
    QSizePolicy,
    QSlider,
    QStyle,
    QStyleOptionSlider,
    QVBoxLayout,
)

PLAYBACK_RATES = (0.5, 0.75, 1.0, 1.25, 1.5, 2.0, 3.0)
JUMP_MS = 10_000


def format_media_time(ms):
    seconds = max(0, int(ms) // 1000)
    hours, rem = divmod(seconds, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f'{hours}:{minutes:02d}:{secs:02d}'
    return f'{minutes:02d}:{secs:02d}'


class SeekSlider(QSlider):
    """支持播放中直接点击定位与平滑拖拽的视频进度条。"""

    def __init__(self, orientation, parent=None):
        super().__init__(orientation, parent)
        self._dragging = False

    def _value_for_pos(self, pos):
        opt = QStyleOptionSlider()
        self.initStyleOption(opt)
        groove = self.style().subControlRect(QStyle.ComplexControl.CC_Slider, opt, QStyle.SubControl.SC_SliderGroove, self)
        handle = self.style().subControlRect(QStyle.ComplexControl.CC_Slider, opt, QStyle.SubControl.SC_SliderHandle, self)
        if self.orientation() == Qt.Orientation.Horizontal:
            span = max(1, groove.width() - handle.width())
            offset = pos.x() - groove.x() - handle.width() // 2
        else:
            span = max(1, groove.height() - handle.height())
            offset = pos.y() - groove.y() - handle.height() // 2
        offset = max(0, min(span, offset))
        return QStyle.sliderValueFromPosition(self.minimum(), self.maximum(), offset, span, opt.upsideDown)

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and self.isEnabled():
            self._dragging = True
            self.setSliderDown(True)
            self.sliderPressed.emit()
            value = self._value_for_pos(event.position().toPoint())
            self.setValue(value)
            self.sliderMoved.emit(value)
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self._dragging and self.isEnabled():
            value = self._value_for_pos(event.position().toPoint())
            self.setValue(value)
            self.sliderMoved.emit(value)
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if self._dragging and event.button() == Qt.MouseButton.LeftButton:
            value = self._value_for_pos(event.position().toPoint())
            self.setValue(value)
            self._dragging = False
            self.setSliderDown(False)
            self.sliderReleased.emit()
            event.accept()
            return
        super().mouseReleaseEvent(event)


class VideoPreview(QDialog):
    def __init__(self, parent, filename, *, data=None):
        super().__init__(parent)
        path = Path(filename)
        self.setWindowTitle(path.name)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.setWindowFlags(
            Qt.WindowType.Dialog
            | Qt.WindowType.WindowTitleHint
            | Qt.WindowType.WindowSystemMenuHint
            | Qt.WindowType.WindowCloseButtonHint
            | Qt.WindowType.WindowMinMaxButtonsHint
        )
        self.setWindowModality(Qt.WindowModality.NonModal)
        self.setSizeGripEnabled(True)
        self.setMinimumSize(480, 320)
        self.resize(900, 560)

        self._scrubbing = False
        self._resume_after_scrub = False
        self.playback_rate = 1.0

        self.player = QMediaPlayer(self)
        self.audio = QAudioOutput(self)
        self.player.setAudioOutput(self.audio)
        self.screen = QVideoWidget(self)
        self.screen.setAccessibleName('视频画面')
        self.screen.setMinimumSize(320, 180)
        self.screen.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.player.setVideoOutput(self.screen)

        self.back_button = QPushButton('-10s', self)
        self.back_button.setAccessibleName('后退 10 秒')
        self.back_button.setToolTip('后退 10 秒 (←)')
        self.back_button.setEnabled(False)
        self.back_button.clicked.connect(lambda: self.jump(-JUMP_MS))

        self.play_button = QPushButton('播放', self)
        self.play_button.setToolTip('播放 / 暂停 (空格)')
        self.play_button.clicked.connect(self.toggle_playback)

        self.forward_button = QPushButton('+10s', self)
        self.forward_button.setAccessibleName('快进 10 秒')
        self.forward_button.setToolTip('快进 10 秒 (→)')
        self.forward_button.setEnabled(False)
        self.forward_button.clicked.connect(lambda: self.jump(JUMP_MS))

        self.position = SeekSlider(Qt.Orientation.Horizontal, self)
        self.position.setRange(0, 1000)
        self.position.setEnabled(False)
        self.position.setAccessibleName('视频播放进度')
        self.position.sliderPressed.connect(self._on_scrub_start)
        self.position.sliderMoved.connect(self._on_scrub_move)
        self.position.sliderReleased.connect(self._on_scrub_end)
        self.position.valueChanged.connect(self._on_value_changed)

        self.time_label = QLabel('00:00 / 00:00', self)
        self.time_label.setTextFormat(Qt.TextFormat.PlainText)
        self.time_label.setAccessibleName('视频播放时间')

        self.speed_button = QPushButton('1x', self)
        self.speed_button.setAccessibleName('播放倍速')
        self.speed_button.setToolTip('切换播放倍速')
        self.speed_menu = QMenu(self.speed_button)
        self._speed_group = QActionGroup(self.speed_menu)
        self._speed_group.setExclusive(True)
        self._speed_actions = {}
        for rate in PLAYBACK_RATES:
            action = self.speed_menu.addAction(f'{rate:g}x')
            action.setCheckable(True)
            action.setChecked(rate == 1.0)
            action.triggered.connect(lambda checked=False, value=rate: self.set_playback_rate(value))
            self._speed_group.addAction(action)
            self._speed_actions[rate] = action
        self.speed_button.setMenu(self.speed_menu)

        self.close_button = QPushButton('退出', self)
        self.close_button.setAccessibleName('退出视频预览')
        self.close_button.setToolTip('退出预览 (Esc)')
        self.close_button.clicked.connect(self.close)

        controls = QHBoxLayout()
        controls.addWidget(self.back_button)
        controls.addWidget(self.play_button)
        controls.addWidget(self.forward_button)
        controls.addWidget(self.position, 1)
        controls.addWidget(self.time_label)
        controls.addWidget(self.speed_button)
        controls.addWidget(self.close_button)

        self.error_message = QLabel(self)
        self.error_message.setTextFormat(Qt.TextFormat.PlainText)
        self.error_message.setWordWrap(True)
        self.error_message.hide()
        layout = QVBoxLayout(self)
        layout.addWidget(self.screen, 1)
        layout.addWidget(self.error_message)
        layout.addLayout(controls)

        self.player.playbackStateChanged.connect(self.update_play_button)
        self.player.positionChanged.connect(self.update_progress)
        self.player.durationChanged.connect(self.update_progress)
        self.player.seekableChanged.connect(self.update_progress)
        self.player.errorOccurred.connect(self.show_error)
        if data is None:
            self.player.setSource(QUrl.fromLocalFile(str(path.resolve(strict=True))))
        else:
            # QMediaPlayer 异步读取设备，缓冲区与对话框具有相同的生命周期。
            self.buffer = QBuffer(self)
            self.buffer.setData(data)
            if not self.buffer.open(QIODevice.OpenModeFlag.ReadOnly):
                raise OSError(self.buffer.errorString())
            name_hint = QUrl()
            name_hint.setPath(path.name)
            self.player.setSourceDevice(self.buffer, name_hint)

    def open(self):
        # macOS 上 QDialog.open() 默认以无标题栏且不可缩放的 sheet 展示，改为非模态独立可缩放窗口。
        self.setWindowModality(Qt.WindowModality.NonModal)
        self.show()
        self.raise_()
        self.activateWindow()

    def toggle_playback(self):
        if self.player.playbackState() == QMediaPlayer.PlaybackState.PlayingState:
            self.player.pause()
        else:
            if self.player.mediaStatus() == QMediaPlayer.MediaStatus.EndOfMedia:
                self.player.setPosition(0)
            self.player.play()
            if self.playback_rate != 1.0:
                self.player.setPlaybackRate(self.playback_rate)

    def update_play_button(self, state):
        self.play_button.setText('暂停' if state == QMediaPlayer.PlaybackState.PlayingState else '播放')

    def set_playback_rate(self, rate):
        value = float(rate)
        self.playback_rate = value
        self.player.setPlaybackRate(value)
        self.speed_button.setText(f'{value:g}x')
        action = self._speed_actions.get(value)
        if action is not None:
            action.setChecked(True)

    def jump(self, delta_ms):
        duration = self.player.duration()
        if not self.player.isSeekable() or duration <= 0:
            return
        target = max(0, min(duration, self.player.position() + int(delta_ms)))
        self.player.setPosition(target)
        with QSignalBlocker(self.position):
            self.position.setValue(target * self.position.maximum() // duration)
        self.time_label.setText(f'{format_media_time(target)} / {format_media_time(duration)}')

    def seek(self, value):
        duration = self.player.duration()
        if self.player.isSeekable() and duration > 0:
            target = duration * value // self.position.maximum()
            self.player.setPosition(target)
            self.time_label.setText(f'{format_media_time(target)} / {format_media_time(duration)}')

    def _on_scrub_start(self):
        self._scrubbing = True
        self._resume_after_scrub = self.player.playbackState() == QMediaPlayer.PlaybackState.PlayingState
        if self._resume_after_scrub:
            self.player.pause()

    def _on_scrub_move(self, value):
        duration = self.player.duration()
        if duration > 0:
            preview_ms = duration * value // self.position.maximum()
            self.time_label.setText(f'{format_media_time(preview_ms)} / {format_media_time(duration)}')

    def _on_scrub_end(self):
        self._scrubbing = False
        self.seek(self.position.value())
        if self._resume_after_scrub:
            self._resume_after_scrub = False
            self.player.play()
            if self.playback_rate != 1.0:
                self.player.setPlaybackRate(self.playback_rate)

    def _on_value_changed(self, value):
        if not self._scrubbing:
            self.seek(value)

    def update_progress(self, *_):
        duration = self.player.duration()
        can_seek = duration > 0 and self.player.isSeekable()
        self.position.setEnabled(can_seek)
        self.back_button.setEnabled(can_seek)
        self.forward_button.setEnabled(can_seek)
        if duration > 0 and not self._scrubbing and not self.position.isSliderDown():
            pos = self.player.position()
            with QSignalBlocker(self.position):
                self.position.setValue(pos * self.position.maximum() // duration)
            self.time_label.setText(f'{format_media_time(pos)} / {format_media_time(duration)}')

    def show_error(self, error, message):
        if error != QMediaPlayer.Error.NoError:
            self.error_message.setText(message or '当前媒体后端无法播放此视频。')
            self.error_message.show()
            self.play_button.setEnabled(False)

    def keyPressEvent(self, event):
        key = event.key()
        if key == Qt.Key.Key_Space:
            self.toggle_playback()
            event.accept()
            return
        if key == Qt.Key.Key_Left:
            self.jump(-JUMP_MS)
            event.accept()
            return
        if key == Qt.Key.Key_Right:
            self.jump(JUMP_MS)
            event.accept()
            return
        if key == Qt.Key.Key_Escape:
            self.close()
            event.accept()
            return
        super().keyPressEvent(event)

    def release_media(self):
        self.player.stop()
        self.player.setSource(QUrl())
        self.player.setSourceDevice(None)

    def done(self, result):
        self.release_media()
        super().done(result)

    def closeEvent(self, event):
        self.release_media()
        super().closeEvent(event)
