"""閲覧専用レビュー用パッケージへ安全な元画面とローカル資産を格納する。"""

from __future__ import annotations

from collections.abc import Iterable, MutableMapping
import hashlib
from pathlib import Path
import re
from urllib.parse import quote, unquote, urlsplit

from bs4 import BeautifulSoup, Tag
import lxml.etree as etree

from markup_diff_review.extractor import _checkbox_text, annotate_original_html
from markup_diff_review.localization import translate
from markup_diff_review.models import SourceNodeDiffAnnotation, SourceNodeGapAnnotation
from markup_diff_review.review_package import ReviewPackageError

ORIGINAL_ASSET_DIRECTORY = "assets/original"
ORIGINAL_PAGE_ASSET_PREFIX = "../../assets/original"
ORIGINAL_OVERLAY_STYLESHEET_URL = "../../assets/original-overlay.css"

_RESOURCE_SUFFIXES = frozenset(
    {
        ".apng",
        ".avif",
        ".css",
        ".eot",
        ".gif",
        ".ico",
        ".jpeg",
        ".jpg",
        ".mp3",
        ".mp4",
        ".ogg",
        ".otf",
        ".png",
        ".svg",
        ".ttf",
        ".wav",
        ".webm",
        ".webp",
        ".woff",
        ".woff2",
    }
)
_REMOVED_ELEMENTS = (
    "script",
    "iframe",
    "object",
    "embed",
    "base",
    "noscript",
)
_REMOVED_FORM_CONTROLS = (
    "button",
    "input",
    "option",
    "select",
    "textarea",
)
_REMOVED_SVG_ELEMENTS = frozenset(
    {
        "animate",
        "animatemotion",
        "animatetransform",
        "audio",
        "discard",
        "embed",
        "foreignobject",
        "iframe",
        "object",
        "script",
        "set",
        "video",
    }
)
_SVG_CSS_URL_ATTRIBUTES = frozenset(
    {
        "clip-path",
        "cursor",
        "fill",
        "filter",
        "marker",
        "marker-end",
        "marker-mid",
        "marker-start",
        "mask",
        "stroke",
    }
)
_URL_ATTRIBUTES = frozenset(
    {
        "action",
        "cite",
        "data",
        "formaction",
        "longdesc",
        "manifest",
        "ping",
    }
)
_CSS_IMPORT_PATTERN = re.compile(
    r"@import(?:\s|/\*.*?\*/)*(?:url\([^)]*\)|(?:\"[^\"]*\"|'[^']*'))[^;]*;?",
    re.IGNORECASE | re.DOTALL,
)
_CSS_URL_PATTERN = re.compile(
    r"url\(\s*(?P<quote>['\"]?)(?P<url>.*?)(?P=quote)\s*\)",
    re.IGNORECASE,
)
_SAFE_DATA_URL_PATTERN = re.compile(
    r"^data:(?:image/(?:apng|avif|gif|jpeg|png|webp)|"
    r"audio/(?:mpeg|ogg|wav|webm)|video/(?:mp4|ogg|webm)|"
    r"font/(?:otf|ttf|woff|woff2)|application/(?:font-woff|font-woff2));",
    re.IGNORECASE,
)
_ORIGINAL_CSP = (
    "default-src 'self' data:; script-src 'none'; connect-src 'none'; "
    "object-src 'none'; style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data:; font-src 'self' data:; media-src 'self' data:; "
    "frame-src 'none'; base-uri 'none'; form-action 'none'"
)


def package_original_html(
    html: str,
    *,
    site_root: Path,
    page_path: str,
    files: MutableMapping[str, bytes],
    annotations: (
        Iterable[SourceNodeDiffAnnotation | SourceNodeGapAnnotation] | None
    ) = None,
) -> bytes:
    """元HTMLを無害化し、参照するサイト内資産をパッケージへ追加する。

    注釈付き表示では無害化前のDOM順を使ってsource node IDを解決する必要が
    あるため、差分注釈を先に付与してから危険要素を除去する。

    Args:
        html: UTF-8へデコード済みの元HTML。
        site_root: 対象HTMLを含むold/newサイトルート。
        page_path: サイトルート基準のHTML相対パス。
        files: ZIPへ追加する内部パスと内容の可変辞書。
        annotations: 注釈付き元画面だけに付ける差分注釈。Noneは注釈なし。

    Returns:
        パッケージ内だけを参照する無害化済みHTML bytes。

    Raises:
        ReviewPackageError: ページパスまたはサイトルートが不正な場合。
    """
    root, source_path = _validated_source_path(site_root, page_path)
    if annotations is not None:
        html = annotate_original_html(
            html,
            annotations,
            stylesheet_url=ORIGINAL_OVERLAY_STYLESHEET_URL,
        )

    soup = BeautifulSoup(html, "lxml")
    for element in tuple(soup.find_all(_REMOVED_ELEMENTS)):
        element.decompose()
    for meta in tuple(soup.find_all("meta")):
        if str(meta.get("http-equiv", "")).strip().lower() == "refresh":
            meta.decompose()
    for form in tuple(soup.find_all("form")):
        form.unwrap()
    for control in tuple(soup.find_all(_REMOVED_FORM_CONTROLS)):
        # checkboxの状態だけを静的な記号へ残し、フォーム動作を除く。
        checkbox_text = _checkbox_text(control)
        if checkbox_text:
            mark = soup.new_tag("span")
            mark["class"] = "adr-static-checkbox"
            mark["role"] = "img"
            mark["aria-label"] = (
                translate("完了") if checkbox_text == "[x]" else translate("未完了")
            )
            mark.string = checkbox_text
            control.replace_with(mark)
            continue
        control.decompose()

    for element in tuple(soup.find_all(True)):
        _sanitize_element(
            element,
            root=root,
            source_path=source_path,
            files=files,
        )

    _install_content_security_policy(soup)
    return str(soup).encode("utf-8")


def build_original_srcdoc(
    html: bytes,
    *,
    source_asset_prefix: str = "../../assets/",
    target_asset_prefix: str = "../assets/",
) -> str:
    """安全化済み元HTMLの資産参照だけをsrcdoc基準へ変換する。

    Args:
        html: ``package_original_html``が生成した安全化済みHTML。
        source_asset_prefix: 単独元画面ファイルから見た資産接頭辞。
        target_asset_prefix: 元画面比較ファイルから見た資産接頭辞。

    Returns:
        本文と非取得属性を維持したsrcdoc用HTML文字列。
    """
    soup = BeautifulSoup(html, "lxml")
    for element in soup.find_all(True):
        for attribute in ("href", "src", "poster", "background", "xlink:href"):
            if attribute not in element.attrs:
                continue
            element.attrs[attribute] = _rewritten_asset_prefix(
                str(element.attrs[attribute]),
                source_asset_prefix=source_asset_prefix,
                target_asset_prefix=target_asset_prefix,
            )
        if "srcset" in element.attrs:
            element.attrs["srcset"] = _rewritten_srcset_asset_prefix(
                str(element.attrs["srcset"]),
                source_asset_prefix=source_asset_prefix,
                target_asset_prefix=target_asset_prefix,
            )
        if "style" in element.attrs:
            element.attrs["style"] = _rewritten_css_asset_prefix(
                str(element.attrs["style"]),
                source_asset_prefix=source_asset_prefix,
                target_asset_prefix=target_asset_prefix,
            )
        if element.name == "style" and element.string is not None:
            css = _rewritten_css_asset_prefix(
                str(element.string),
                source_asset_prefix=source_asset_prefix,
                target_asset_prefix=target_asset_prefix,
            )
            element.clear()
            element.append(css)
    return str(soup)


def _rewritten_asset_prefix(
    value: str,
    *,
    source_asset_prefix: str,
    target_asset_prefix: str,
) -> str:
    """資産参照が指定接頭辞で始まる場合だけ基準を変更する。

    Args:
        value: HTMLまたはCSSから取り出した単一URL。
        source_asset_prefix: 変換前の資産接頭辞。
        target_asset_prefix: 変換後の資産接頭辞。

    Returns:
        一致する資産参照だけを変換したURL。
    """
    if not value.startswith(source_asset_prefix):
        return value
    return f"{target_asset_prefix}{value.removeprefix(source_asset_prefix)}"


def _rewritten_srcset_asset_prefix(
    value: str,
    *,
    source_asset_prefix: str,
    target_asset_prefix: str,
) -> str:
    """srcset候補のURL部分だけをsrcdoc基準へ変換する。

    Args:
        value: 安全化済みsrcset属性値。
        source_asset_prefix: 変換前の資産接頭辞。
        target_asset_prefix: 変換後の資産接頭辞。

    Returns:
        descriptorを維持して資産URLだけを変換したsrcset。
    """
    candidates: list[str] = []
    for raw_candidate in value.split(","):
        parts = raw_candidate.strip().split(maxsplit=1)
        if not parts:
            continue
        rewritten = _rewritten_asset_prefix(
            parts[0],
            source_asset_prefix=source_asset_prefix,
            target_asset_prefix=target_asset_prefix,
        )
        candidates.append(f"{rewritten} {parts[1]}" if len(parts) == 2 else rewritten)
    return ", ".join(candidates)


def _rewritten_css_asset_prefix(
    css: str,
    *,
    source_asset_prefix: str,
    target_asset_prefix: str,
) -> str:
    """CSSのurl()だけをsrcdoc基準へ変換する。

    Args:
        css: 安全化済みstyle属性またはstyle要素のCSS。
        source_asset_prefix: 変換前の資産接頭辞。
        target_asset_prefix: 変換後の資産接頭辞。

    Returns:
        contentなどのCSS文字列を維持してurl()だけを変換したCSS。
    """

    def replace_url(match: re.Match[str]) -> str:
        """一つのCSS url()の資産接頭辞だけを変換する。"""
        rewritten = _rewritten_asset_prefix(
            match.group("url").strip(),
            source_asset_prefix=source_asset_prefix,
            target_asset_prefix=target_asset_prefix,
        )
        return f'url("{rewritten}")'

    return _CSS_URL_PATTERN.sub(replace_url, css)


def _validated_source_path(site_root: Path, page_path: str) -> tuple[Path, Path]:
    """サイトルートとページ相対パスを解決し、ルート外参照を拒否する。

    Args:
        site_root: old/newサイトルート。
        page_path: サイトルート基準のHTML相対パス。

    Returns:
        解決済みサイトルートとページファイルの組。

    Raises:
        ReviewPackageError: 入力がファイルを指さないかルート外を指す場合。
    """
    relative_path = Path(page_path)
    if relative_path.is_absolute() or ".." in relative_path.parts:
        raise ReviewPackageError("original page path must stay under site root")
    root = site_root.resolve()
    source_path = (root / relative_path).resolve()
    try:
        source_path.relative_to(root)
    except ValueError as exc:
        raise ReviewPackageError(
            "original page path must stay under site root"
        ) from exc
    if not source_path.is_file():
        raise ReviewPackageError("original page must be a file")
    return root, source_path


def _sanitize_element(
    element: Tag,
    *,
    root: Path,
    source_path: Path,
    files: MutableMapping[str, bytes],
) -> None:
    """一つの要素から能動的属性を除き、許可資産だけを相対参照へ直す。

    Args:
        element: 無害化対象のHTML要素。
        root: 解決済みサイトルート。
        source_path: URL解決の基準となる元HTMLファイル。
        files: ZIPへ追加する内部ファイル辞書。
    """
    for attribute in tuple(element.attrs):
        lower_attribute = attribute.lower()
        if (
            lower_attribute.startswith("on")
            or lower_attribute in _URL_ATTRIBUTES
            or lower_attribute in {"autofocus", "contenteditable"}
        ):
            del element.attrs[attribute]
    for attribute in ("crossorigin", "integrity", "nonce"):
        element.attrs.pop(attribute, None)

    if element.name == "a":
        href = str(element.get("href", "")).strip()
        if not _is_safe_fragment(href):
            element.attrs.pop("href", None)
        for attribute in ("download", "ping", "referrerpolicy", "target"):
            element.attrs.pop(attribute, None)
    elif element.name == "link":
        _sanitize_link_element(
            element,
            root=root,
            source_path=source_path,
            files=files,
        )
        if element.parent is None:
            return
    elif element.name == "image":
        _sanitize_svg_image_element(
            element,
            root=root,
            source_path=source_path,
            files=files,
        )
    elif "href" in element.attrs:
        href = str(element.get("href", "")).strip()
        if not _is_safe_fragment(href):
            element.attrs.pop("href", None)
    if element.name != "image":
        element.attrs.pop("xlink:href", None)

    for attribute in ("src", "poster", "background"):
        if attribute not in element.attrs:
            continue
        rewritten = _package_resource_url(
            str(element.attrs[attribute]),
            root=root,
            source_path=source_path,
            files=files,
            html_reference=True,
        )
        if rewritten is None:
            del element.attrs[attribute]
        else:
            element.attrs[attribute] = rewritten
    if "srcset" in element.attrs:
        rewritten_srcset = _sanitize_srcset(
            str(element.attrs["srcset"]),
            root=root,
            source_path=source_path,
            files=files,
        )
        if rewritten_srcset:
            element.attrs["srcset"] = rewritten_srcset
        else:
            del element.attrs["srcset"]
    if "style" in element.attrs:
        element.attrs["style"] = _sanitize_css(
            str(element.attrs["style"]),
            root=root,
            source_path=source_path,
            files=files,
            html_reference=True,
        )
    if element.name == "style" and element.string is not None:
        sanitized_css = _sanitize_css(
            str(element.string),
            root=root,
            source_path=source_path,
            files=files,
            html_reference=True,
        )
        element.clear()
        element.append(sanitized_css)


def _sanitize_svg_image_element(
    element: Tag,
    *,
    root: Path,
    source_path: Path,
    files: MutableMapping[str, bytes],
) -> None:
    """HTML内SVG image要素のローカル参照だけを同梱資産へ変換する。

    Args:
        element: SVG image要素。
        root: 解決済みサイトルート。
        source_path: URL解決の基準となる元HTMLファイル。
        files: ZIPへ追加する内部ファイル辞書。
    """
    for attribute in ("href", "xlink:href"):
        if attribute not in element.attrs:
            continue
        value = str(element.attrs[attribute]).strip()
        if _is_safe_fragment(value):
            continue
        rewritten = _package_resource_url(
            value,
            root=root,
            source_path=source_path,
            files=files,
            html_reference=True,
        )
        if rewritten is None:
            del element.attrs[attribute]
        else:
            element.attrs[attribute] = rewritten


def _sanitize_link_element(
    element: Tag,
    *,
    root: Path,
    source_path: Path,
    files: MutableMapping[str, bytes],
) -> None:
    """link要素を差分注釈CSSまたはサイト内CSSだけへ制限する。

    Args:
        element: link要素。
        root: 解決済みサイトルート。
        source_path: URL解決の基準となる元HTMLファイル。
        files: ZIPへ追加する内部ファイル辞書。
    """
    if element.has_attr("data-adr-original-overlay-style"):
        element["href"] = ORIGINAL_OVERLAY_STYLESHEET_URL
        element["rel"] = "stylesheet"
        return
    rel_attribute = element.get("rel")
    if rel_attribute is None:
        rel: set[str] = set()
    elif isinstance(rel_attribute, str):
        rel = {rel_attribute.lower()}
    else:
        rel = {str(value).lower() for value in rel_attribute}
    if "stylesheet" not in rel:
        element.decompose()
        return
    rewritten = _package_resource_url(
        str(element.get("href", "")),
        root=root,
        source_path=source_path,
        files=files,
        html_reference=True,
        expected_suffix=".css",
    )
    if rewritten is None:
        element.decompose()
        return
    element["href"] = rewritten
    element["rel"] = "stylesheet"
    element.attrs.pop("as", None)


def _sanitize_srcset(
    value: str,
    *,
    root: Path,
    source_path: Path,
    files: MutableMapping[str, bytes],
) -> str:
    """srcset候補から安全な画像だけを残す。

    Args:
        value: srcset属性値。
        root: 解決済みサイトルート。
        source_path: URL解決の基準となる元HTMLファイル。
        files: ZIPへ追加する内部ファイル辞書。

    Returns:
        パッケージ参照へ変換したsrcset。候補がなければ空文字列。
    """
    candidates: list[str] = []
    for raw_candidate in value.split(","):
        parts = raw_candidate.strip().split()
        if not parts or parts[0].lower().startswith("data:"):
            continue
        rewritten = _package_resource_url(
            parts[0],
            root=root,
            source_path=source_path,
            files=files,
            html_reference=True,
        )
        if rewritten is None:
            continue
        descriptor = " ".join(parts[1:])
        candidates.append(f"{rewritten} {descriptor}".rstrip())
    return ", ".join(candidates)


def _sanitize_css(
    css: str,
    *,
    root: Path,
    source_path: Path,
    files: MutableMapping[str, bytes],
    html_reference: bool,
    processing_paths: set[Path] | None = None,
) -> str:
    """CSS importを除去し、url参照を許可したローカル資産へ限定する。

    Args:
        css: 無害化対象のCSS。
        root: 解決済みサイトルート。
        source_path: CSS URL解決の基準ファイル。
        files: ZIPへ追加する内部ファイル辞書。
        html_reference: HTMLからの参照用URLを生成するか。
        processing_paths: SVG参照の循環を検出する処理中パス集合。

    Returns:
        外部通信を起こさないCSS。
    """
    without_imports = _CSS_IMPORT_PATTERN.sub("", css)

    def replace_url(match: re.Match[str]) -> str:
        """一つのCSS url()を安全な参照または空参照へ置換する。"""
        raw_url = match.group("url").strip()
        if _is_safe_fragment(raw_url):
            return f'url("{raw_url}")'
        rewritten = _package_resource_url(
            raw_url,
            root=root,
            source_path=source_path,
            files=files,
            html_reference=html_reference,
            processing_paths=processing_paths,
        )
        if rewritten is None:
            return 'url("")'
        return f'url("{rewritten}")'

    return _CSS_URL_PATTERN.sub(replace_url, without_imports)


def _sanitize_svg(
    content: bytes,
    *,
    root: Path,
    source_path: Path,
    files: MutableMapping[str, bytes],
    processing_paths: set[Path],
) -> bytes | None:
    """SVGをXMLとして解析し、能動要素と外部参照を除去する。

    Args:
        content: 元SVGのbytes。
        root: 解決済みサイトルート。
        source_path: SVG内URLの基準となる元SVGファイル。
        files: ZIPへ追加する内部ファイル辞書。
        processing_paths: SVG参照の循環を検出する処理中パス集合。

    Returns:
        安全化済みSVG。XMLとして解析できない場合はNone。
    """
    parser = etree.XMLParser(
        resolve_entities=False,
        no_network=True,
        load_dtd=False,
        recover=False,
    )
    try:
        document = etree.fromstring(content, parser=parser)
    except (etree.XMLSyntaxError, ValueError):
        return None
    if not isinstance(document.tag, str) or _xml_local_name(document.tag) != "svg":
        return None

    for element in tuple(document.iter()):
        if not isinstance(element.tag, str):
            continue
        element_name = _xml_local_name(element.tag)
        if element_name in _REMOVED_SVG_ELEMENTS:
            parent = element.getparent()
            if parent is not None:
                parent.remove(element)
            continue
        for attribute in tuple(element.attrib):
            attribute_name = _xml_local_name(attribute)
            if attribute_name.startswith("on") or attribute_name in {
                "autofocus",
                "base",
                "contenteditable",
                "src",
            }:
                del element.attrib[attribute]
                continue
            value = element.attrib[attribute].strip()
            if attribute_name == "href":
                if _is_safe_fragment(value):
                    continue
                rewritten = (
                    _package_resource_url(
                        value,
                        root=root,
                        source_path=source_path,
                        files=files,
                        html_reference=False,
                        processing_paths=processing_paths,
                    )
                    if element_name == "image"
                    else None
                )
                if rewritten is None:
                    del element.attrib[attribute]
                else:
                    element.attrib[attribute] = rewritten
                continue
            if attribute_name == "style" or attribute_name in (_SVG_CSS_URL_ATTRIBUTES):
                element.attrib[attribute] = _sanitize_css(
                    value,
                    root=root,
                    source_path=source_path,
                    files=files,
                    html_reference=False,
                    processing_paths=processing_paths,
                )
        if element_name == "style" and element.text:
            element.text = _sanitize_css(
                element.text,
                root=root,
                source_path=source_path,
                files=files,
                html_reference=False,
                processing_paths=processing_paths,
            )
    return etree.tostring(document, encoding="utf-8", xml_declaration=True)


def _xml_local_name(qualified_name: str) -> str:
    """XMLの名前空間付き名前から小文字のlocal nameを返す。

    Args:
        qualified_name: Clark記法または通常のXML名。

    Returns:
        名前空間を除いた小文字名。
    """
    return etree.QName(qualified_name).localname.lower()


def _package_resource_url(
    value: str,
    *,
    root: Path,
    source_path: Path,
    files: MutableMapping[str, bytes],
    html_reference: bool,
    expected_suffix: str | None = None,
    processing_paths: set[Path] | None = None,
) -> str | None:
    """サイト内資産を内容ハッシュ名で格納して参照URLを返す。

    Args:
        value: HTMLまたはCSS内のURL。
        root: 解決済みサイトルート。
        source_path: 相対URLの基準ファイル。
        files: ZIPへ追加する内部ファイル辞書。
        html_reference: HTMLからの参照用URLを生成するか。
        expected_suffix: link要素などが要求する拡張子。
        processing_paths: SVG参照の循環を検出する処理中パス集合。

    Returns:
        パッケージ内相対URL。危険または対象外ならNone。
    """
    normalized_value = value.strip().strip("'\"")
    if _is_safe_data_url(normalized_value) and expected_suffix is None:
        return normalized_value
    parts = urlsplit(normalized_value)
    if (
        not normalized_value
        or parts.scheme
        or parts.netloc
        or normalized_value.startswith(("//", "\\"))
    ):
        return None
    decoded_path = unquote(parts.path)
    if not decoded_path or "\\" in decoded_path or "\x00" in decoded_path:
        return None
    resource_path = (
        root / decoded_path.lstrip("/")
        if decoded_path.startswith("/")
        else source_path.parent / decoded_path
    ).resolve()
    try:
        resource_path.relative_to(root)
    except ValueError:
        return None
    suffix = resource_path.suffix.lower()
    if (
        suffix not in _RESOURCE_SUFFIXES
        or (expected_suffix is not None and suffix != expected_suffix)
        or (suffix == ".css" and expected_suffix != ".css")
        or not resource_path.is_file()
    ):
        return None
    active_paths = processing_paths if processing_paths is not None else set()
    if resource_path in active_paths:
        return None
    content = resource_path.read_bytes()
    if suffix == ".css":
        content = _sanitize_css(
            content.decode("utf-8", errors="replace"),
            root=root,
            source_path=resource_path,
            files=files,
            html_reference=False,
            processing_paths=active_paths,
        ).encode("utf-8")
    elif suffix == ".svg":
        active_paths.add(resource_path)
        try:
            sanitized_svg = _sanitize_svg(
                content,
                root=root,
                source_path=resource_path,
                files=files,
                processing_paths=active_paths,
            )
        finally:
            active_paths.remove(resource_path)
        if sanitized_svg is None:
            return None
        content = sanitized_svg
    digest = hashlib.sha256(content).hexdigest()
    archive_name = f"{digest}{suffix}"
    archive_path = f"{ORIGINAL_ASSET_DIRECTORY}/{archive_name}"
    previous = files.setdefault(archive_path, content)
    if previous != content:
        raise ReviewPackageError("review package asset hash collision")
    fragment = (
        f"#{quote(unquote(parts.fragment), safe='-._~:')}" if parts.fragment else ""
    )
    if html_reference:
        return f"{ORIGINAL_PAGE_ASSET_PREFIX}/{archive_name}{fragment}"
    return f"{archive_name}{fragment}"


def _is_safe_data_url(value: str) -> bool:
    """読み込み可能な受動メディアdata URLか判定する。

    Args:
        value: 判定対象URL。

    Returns:
        許可した画像、音声、動画、フォント形式ならTrue。
    """
    return _SAFE_DATA_URL_PATTERN.match(value) is not None


def _is_safe_fragment(value: str) -> bool:
    """同一文書内だけを指すアンカーリンクか判定する。

    Args:
        value: href属性値。

    Returns:
        空でないfragmentだけならTrue。
    """
    return value.startswith("#") and not value.startswith("#//")


def _install_content_security_policy(soup: BeautifulSoup) -> None:
    """元HTMLへ外部通信と能動コンテンツを禁止するCSPを設定する。

    Args:
        soup: 無害化済みの元HTML文書。
    """
    document_root = soup.html if isinstance(soup.html, Tag) else soup
    head = soup.head
    if not isinstance(head, Tag):
        head = soup.new_tag("head")
        document_root.insert(0, head)
    for meta in tuple(head.find_all("meta")):
        if str(meta.get("http-equiv", "")).strip().lower() == (
            "content-security-policy"
        ):
            meta.decompose()
    policy = soup.new_tag("meta")
    policy["http-equiv"] = "Content-Security-Policy"
    policy["content"] = _ORIGINAL_CSP
    head.insert(0, policy)
