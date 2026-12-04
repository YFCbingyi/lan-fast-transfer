"""桌面端本地历史记录：仅在配置文件同目录落盘，不上传、不联网。"""

import json
import os
import threading
import uuid
from datetime import datetime

from app.config import CONFIG_DIR

HISTORY_FILE = os.path.join(CONFIG_DIR, 'history.json')
MAX_RECORDS = 2000
MAX_CHAT_PER_DEVICE = 500

CHAT_SOURCES = ('pc', 'remote_pc', 'phone', 'system')


class HistoryStore:
    """线程安全的本地消息/传输记录存储。

    记录内容只保存在用户本机；写盘采用临时文件 + 原子替换，避免退出时留半截文件。
    """

    def __init__(self, path=HISTORY_FILE, max_records=MAX_RECORDS):
        self.path = path
        self.max_records = max(1, int(max_records))
        self._lock = threading.Lock()
        self._records = []
        self._load()

    def _load(self):
        if not os.path.exists(self.path):
            return
        try:
            with open(self.path, 'r', encoding='utf-8') as f:
                data = json.load(f)
            raw = data.get('records', []) if isinstance(data, dict) else []
            records = []
            for item in raw:
                if isinstance(item, dict):
                    normalized = self._normalize(item)
                    if normalized:
                        records.append(normalized)
            self._records = records[-self.max_records:]
        except Exception as e:
            print(f"加载历史记录失败: {e}")

    @staticmethod
    def _normalize(record):
        content = str(record.get('content') or '').strip()
        if not content:
            return None
        size = record.get('size')
        try:
            size = int(size) if size not in (None, '') else None
        except (TypeError, ValueError):
            size = None
        return {
            'id': str(record.get('id') or uuid.uuid4().hex[:8]),
            'timestamp': str(record.get('timestamp') or ''),
            'date': str(record.get('date') or ''),
            'time': str(record.get('time') or ''),
            'source': str(record.get('source') or 'system'),
            'type': str(record.get('type') or 'text'),
            'direction': str(record.get('direction') or 'system'),
            'device_key': str(record.get('device_key') or ''),
            'device_name': str(record.get('device_name') or '')[:120],
            'content': content[:500],
            'size': size,
            'path': str(record.get('path') or '')[:500],
            'image_path': str(record.get('image_path') or '')[:500],
        }

    def add(self, content, source, *, device_key='', device_name='',
            is_file=False, size=None, path='', source_key='', image_path=''):
        """追加一条记录并立即落盘。source 语义与 add_message 一致。"""
        content = str(content or '').strip()
        if not content:
            return None

        now = datetime.now()
        key = device_key or source_key or ''
        direction = ('sent' if source == 'pc' else
                     'received' if source in ('phone', 'remote_pc') else 'system')
        record = self._normalize({
            'id': uuid.uuid4().hex[:8],
            'timestamp': now.isoformat(timespec='seconds'),
            'date': now.strftime('%Y-%m-%d'),
            'time': now.strftime('%H:%M'),
            'source': source,
            'type': ('image' if image_path else
                     'file' if is_file else
                     'system' if source == 'system' else 'text'),
            'direction': direction,
            'device_key': key,
            'device_name': device_name,
            'content': content,
            'size': size,
            'path': path,
            'image_path': image_path,
        })

        with self._lock:
            self._records.append(record)
            if len(self._records) > self.max_records:
                del self._records[:-self.max_records]
            self._save_locked()
        return record

    def all(self):
        """按时间升序返回副本。"""
        with self._lock:
            return list(self._records)

    def recent_first(self):
        """按时间降序返回副本，供历史窗口展示。"""
        with self._lock:
            return list(reversed(self._records))

    def chat_history(self):
        """从记录还原各设备的聊天历史，用于重启后继续查看会话。"""
        result = {}
        for record in self.all():
            if record['source'] not in CHAT_SOURCES or not record['device_key']:
                continue
            result.setdefault(record['device_key'], []).append({
                'content': record['content'],
                'source': record['source'],
                'is_file': record['type'] in ('file', 'image'),
                'timestamp': record['time'],
                'image_path': record.get('image_path', ''),
            })
        for key in result:
            result[key] = result[key][-MAX_CHAT_PER_DEVICE:]
        return result

    def clear(self):
        with self._lock:
            self._records = []
            self._save_locked()

    def _save_locked(self):
        try:
            directory = os.path.dirname(self.path)
            if directory:
                os.makedirs(directory, exist_ok=True)
            tmp_path = f'{self.path}.tmp'
            with open(tmp_path, 'w', encoding='utf-8') as f:
                json.dump({'version': 1, 'records': self._records}, f,
                          indent=2, ensure_ascii=False)
            os.replace(tmp_path, self.path)
        except Exception as e:
            print(f"保存历史记录失败: {e}")
