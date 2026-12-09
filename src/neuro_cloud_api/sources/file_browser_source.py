"""Synchronous client for the File Browser 2.x file API."""

import json
import shutil
from datetime import datetime
from http.client import HTTPException
from pathlib import Path, PurePosixPath
from tempfile import NamedTemporaryFile
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from .. import errors
from ..models import StorageItem, StorageItemKind
from .base_source import BaseSource
from .source_type import SourceType


def normalize_endpoint(value: str) -> str:
    value = value.strip().rstrip("/")
    url = urlsplit(value)
    if (url.scheme not in {"http", "https"} or not url.hostname or url.username is not None
            or url.query or url.fragment or any(c.isspace() for c in value)):
        raise ValueError("Укажите базовый HTTP(S)-адрес File Browser без учётных данных.")
    _ = url.port  # Validate the port before saving the address.
    return url._replace(netloc=url.netloc.lower()).geturl()


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class FileBrowserSource(BaseSource):
    def __init__(self, endpoint: str, username: str, password: str):
        super().__init__("", SourceType.FILE_BROWSER)
        self.endpoint = normalize_endpoint(endpoint)
        if not username or not password:
            raise ValueError("Укажите пользователя и пароль File Browser.")
        self._username = username
        self._password = password
        self._opener = build_opener(_NoRedirect())

    @staticmethod
    def _path(path: str) -> str:
        if (not path.startswith("/") or "\\" in path or "\x00" in path
                or any(p in {".", ".."} for p in path.split("/"))):
            raise ValueError("Некорректный путь File Browser.")
        return quote(path, safe="/")

    def _open(self, endpoint, method="GET", body=None, headers=None):
        request = Request(self.endpoint + "/api/" + endpoint, data=body, method=method,
                          headers=headers or {})
        try:
            return self._opener.open(request, timeout=20)
        except HTTPError as exc:
            status = exc.code
            exc.close()
            if status == 401 or (endpoint == "login" and status == 403):
                raise errors.CloudAuthenticationError("File Browser отклонил вход или сеанс.") from None
            error = {
                403: errors.RemotePermissionError,
                404: errors.RemoteNotFoundError,
                409: errors.RemoteExistsError,
                429: errors.CloudRateLimitError,
            }.get(status, errors.ProviderError)
            raise error(f"File Browser вернул HTTP {status}.") from None
        except (OSError, URLError, HTTPException):
            raise errors.CloudConnectionError("Нет ответа от File Browser. Проверьте адрес и VPN.") from None

    def _login(self):
        data = json.dumps({"username": self._username, "password": self._password}).encode()
        with self._open("login", "POST", data, {"Content-Type": "application/json"}) as response:
            try:
                token = response.read(65536).decode().strip()
            except (OSError, HTTPException):
                raise errors.CloudConnectionError("Ответ File Browser прерван.") from None
            except UnicodeError:
                raise errors.ProviderError("Некорректный ответ File Browser.") from None
        if token.count(".") != 2 or any(c.isspace() for c in token):
            raise errors.ProviderError("File Browser не вернул токен сеанса. Проверьте базовый адрес.")
        self._token = token

    def _request(self, endpoint, method="GET", body=None, headers=None):
        if not self._token:
            self._login()
        try:
            return self._open(endpoint, method, body, {**(headers or {}), "X-Auth": self._token})
        except errors.CloudAuthenticationError:
            self._login()
            if hasattr(body, "seek"):
                body.seek(0)
            return self._open(endpoint, method, body, {**(headers or {}), "X-Auth": self._token})

    def connect(self):
        self._login()
        self._is_connected = True

    def disconnect(self):
        self._token = ""
        self._is_connected = False

    def check_connection(self):
        try:
            self.get_item("/")
            return True
        except errors.NeuroCloudError:
            return False

    def _metadata(self, path):
        with self._request("resources" + self._path(path)) as response:
            try:
                data = json.load(response)
            except (ValueError, UnicodeError):
                raise errors.ProviderError("Некорректный ответ File Browser.") from None
            except (OSError, HTTPException):
                raise errors.CloudConnectionError("Ответ File Browser прерван.") from None
        if not isinstance(data, dict) or "isDir" not in data:
            raise errors.ProviderError("В ответе File Browser отсутствуют метаданные.")
        return data

    @staticmethod
    def _item(path, data):
        modified = data.get("modified")
        return StorageItem(
            name=PurePosixPath(path).name or "/", path=path,
            kind=StorageItemKind.DIRECTORY if data["isDir"] else StorageItemKind.FILE,
            size=data.get("size"),
            modified_at=datetime.fromisoformat(modified.replace("Z", "+00:00")) if modified else None,
        )

    def get_item(self, path):
        path = path.rstrip("/") or "/"
        return self._item(path, self._metadata(path))

    def exists(self, path):
        try:
            self.get_item(path)
            return True
        except errors.RemoteNotFoundError:
            return False

    def iter_items(self, path="/"):
        data = self._metadata(path)
        if not data["isDir"]:
            raise errors.RemoteConflictError("Выбранный путь File Browser ведёт к файлу.")
        for child in data.get("items") or ():
            name = child["name"]
            if name in {"", ".", ".."} or "/" in name or "\\" in name:
                raise errors.ProviderError("File Browser вернул недопустимое имя.")
            yield self._item(path.rstrip("/") + "/" + name, child)

    def _require_parent(self, path):
        if not self.get_item(str(PurePosixPath(path).parent)).is_dir:
            raise errors.RemoteConflictError("Родительский путь File Browser ведёт к файлу.")

    def mkdir(self, path, *, parents=True, exist_ok=True):
        endpoint = "resources" + self._path(path).rstrip("/") + "/"
        if not exist_ok and self.exists(path):
            raise errors.RemoteExistsError("Каталог File Browser уже существует.")
        if not parents:
            self._require_parent(path)
        with self._request(endpoint, "POST", b""):
            pass

    def upload_file(self, local_path, remote_path, *, overwrite=False, create_parents=True):
        if not overwrite and self.exists(remote_path):
            raise errors.RemoteExistsError("Файл File Browser уже существует.")
        if not create_parents:
            self._require_parent(remote_path)
        endpoint = "resources" + self._path(remote_path)
        if overwrite:
            endpoint += "?override=true"
        try:
            stream = Path(local_path).open("rb")
        except FileNotFoundError:
            raise errors.LocalNotFoundError("Локальный файл для отправки отсутствует.") from None
        with stream:
            size = stream.seek(0, 2)
            stream.seek(0)
            with self._request(endpoint, "POST", stream, {
                "Content-Length": str(size), "Content-Type": "application/octet-stream",
            }):
                pass

    def download_into(self, remote_path, output):
        """Stream into a caller-owned temporary file."""
        with self._request("raw" + self._path(remote_path)) as response:
            expected = response.headers.get("Content-Length")
            try:
                shutil.copyfileobj(response, output, length=1024 * 1024)
            except (OSError, HTTPException):
                raise errors.CloudConnectionError("Скачивание из File Browser прервано.") from None
            if expected is not None and output.tell() != int(expected):
                raise errors.CloudConnectionError("File Browser передал неполный файл.")

    def download_file(self, remote_path, local_path, *, overwrite=False, create_parents=True):
        target = Path(local_path)
        if not overwrite and target.exists():
            raise errors.LocalExistsError("Локальный файл уже существует.")
        if create_parents:
            target.parent.mkdir(parents=True, exist_ok=True)
        output = NamedTemporaryFile(dir=target.parent, delete=False)
        temporary = Path(output.name)
        try:
            with output:
                self.download_into(remote_path, output)
            if overwrite:
                temporary.replace(target)
            else:
                try:
                    target.hardlink_to(temporary)
                except FileExistsError:
                    raise errors.LocalExistsError("Локальный файл уже существует.") from None
        finally:
            temporary.unlink(missing_ok=True)

    def delete(self, path, *, recursive=False):
        raise errors.SourceNotImplementedError("Удаление в File Browser не подключено.")

    def copy(self, source, destination, *, overwrite=False):
        raise errors.SourceNotImplementedError("Копирование в File Browser не подключено.")

    def move(self, source, destination, *, overwrite=False):
        raise errors.SourceNotImplementedError("Перемещение в File Browser не подключено.")
