"""Background generation of the catalog report PDFs.

Large catalogs (e.g. ~1,800 items in "Health and Beauty") take minutes to lay
out in WeasyPrint, which used to run inside the web request and end in an
nginx 504. The PDF is now built in a background job; the browser polls for
the status and downloads the finished file.

Rendering is also made much cheaper:
- product images are read from the site's own disk instead of WeasyPrint
  fetching every image back over HTTP through nginx, and
- images are downscaled to print size (cached on disk), so the PDF is not
  hundreds of MB of full-resolution photos.
"""

import hashlib
import io
import mimetypes
import os
import time
import uuid
from urllib.parse import unquote, urlsplit

import frappe
from frappe import _
from frappe.utils import get_url

# Report name -> dotted path of `builder(filters) -> (filename, pdf_bytes)`.
# Only these can be run through the background job.
CATALOG_BUILDERS = {
	"Product Catalog": "cotton_valley.cotton_valley.report.product_catalog.product_catalog.build_product_catalog_pdf",
	"Buyer Catalog": "cotton_valley.cotton_valley.report.buyer_catalog.buyer_catalog.build_buyer_catalog_pdf",
	"Catalog Modern Grid": "cotton_valley.cotton_valley.report.catalog_modern_grid.catalog_modern_grid.build_catalog_modern_grid_pdf",
	"Catalog Old Bridge": "cotton_valley.cotton_valley.report.catalog_old_bridge.catalog_old_bridge.build_catalog_old_bridge_pdf",
}

JOB_TIMEOUT = 60 * 60  # seconds
STATUS_TTL = 24 * 60 * 60  # seconds a finished export stays downloadable
THUMB_TTL = 30 * 24 * 60 * 60  # unused cached thumbnails are pruned after this

# Largest image box in the catalog templates is ~126 CSS px (1.3in); 600px
# keeps product photos at ~300dpi or better on paper.
THUMB_BOX = (600, 600)
THUMB_QUALITY = 82


# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------
def _cache_root():
	# Under private/ but outside private/files, so nothing here is web-served.
	return frappe.get_site_path("private", "catalog_pdf")


def _exports_dir():
	return os.path.join(_cache_root(), "exports")


def _thumbs_dir():
	return os.path.join(_cache_root(), "thumbs")


def _export_path(job_id):
	return os.path.join(_exports_dir(), f"{job_id}.pdf")


def _atomic_write(path, data):
	os.makedirs(os.path.dirname(path), exist_ok=True)
	tmp = f"{path}.{uuid.uuid4().hex}.tmp"
	with open(tmp, "wb") as f:
		f.write(data)
	os.replace(tmp, path)


# ---------------------------------------------------------------------------
# Images: serve site files from disk, downscaled to print size
# ---------------------------------------------------------------------------
def _thumbnail(path):
	"""Return (bytes, mime) of `path` scaled to fit THUMB_BOX, cached on disk."""
	st = os.stat(path)
	key = hashlib.sha1(
		f"{os.path.abspath(path)}|{st.st_mtime_ns}|{st.st_size}|{THUMB_BOX}|{THUMB_QUALITY}".encode()
	).hexdigest()
	cached = os.path.join(_thumbs_dir(), key[:2], f"{key}.jpg")

	if os.path.exists(cached):
		with open(cached, "rb") as f:
			data = f.read()
		try:
			os.utime(cached)  # keep recently used thumbnails from being pruned
		except OSError:
			pass
		return data, "image/jpeg"

	from PIL import Image, ImageOps

	with Image.open(path) as im:
		if im.format == "JPEG":
			im.draft("RGB", THUMB_BOX)  # decode at reduced scale: much faster
		im = ImageOps.exif_transpose(im)
		if im.mode in ("RGBA", "LA", "P"):
			# Flatten transparency onto white (cards have a white background).
			im = im.convert("RGBA")
			bg = Image.new("RGB", im.size, (255, 255, 255))
			bg.paste(im, mask=im.getchannel("A"))
			im = bg
		elif im.mode != "RGB":
			im = im.convert("RGB")
		im.thumbnail(THUMB_BOX, Image.LANCZOS)

		buf = io.BytesIO()
		im.save(buf, "JPEG", quality=THUMB_QUALITY, optimize=True, progressive=True)
		data = buf.getvalue()

	_atomic_write(cached, data)
	return data, "image/jpeg"


def _local_path_for(url_path):
	"""Map a site file URL path to a file on disk.

	Returns None when the path is not a site file URL (/files, /private/files,
	/assets). Raises if it is one but cannot be used, so the image is skipped
	at once instead of being requested from this same server over HTTP, which
	could only fail the same way and costs a round trip per image.
	"""
	url_path = unquote(url_path or "")

	if url_path.startswith("/files/"):
		path = frappe.get_site_path("public", url_path.lstrip("/"))
	elif url_path.startswith("/private/files/"):
		# Only embed private files the requesting user may read.
		file_name = frappe.db.get_value("File", {"file_url": url_path}, "name")
		if not file_name or not frappe.has_permission("File", "read", doc=file_name):
			raise PermissionError(f"Not permitted: {url_path}")
		path = frappe.get_site_path(url_path.lstrip("/"))
	elif url_path.startswith("/assets/"):
		path = os.path.join(frappe.local.sites_path, url_path.lstrip("/"))
	else:
		return None

	if ".." in url_path.split("/") or not os.path.isfile(path):
		raise FileNotFoundError(f"Missing site file: {url_path}")
	return path


def _site_hosts():
	hosts = {(frappe.local.site or "").lower(), "localhost", "127.0.0.1"}
	for url in (get_url(), frappe.conf.get("host_name") or ""):
		netloc = urlsplit(url).netloc.lower()
		if netloc:
			hosts.add(netloc)
			hosts.add(netloc.split(":")[0])
	hosts.discard("")
	return hosts


def get_url_fetcher():
	"""WeasyPrint URL fetcher that reads this site's files from disk.

	Anything that is not a site file URL falls back to WeasyPrint's normal
	fetcher (with a short timeout so a slow remote image cannot stall the job).
	A missing or unreadable image is skipped, as WeasyPrint always did.
	"""
	from weasyprint import urls as wp_urls

	hosts = _site_hosts()

	def resolve(url):
		parts = urlsplit(url)
		if parts.scheme not in ("http", "https"):
			return None
		if parts.netloc.lower() in hosts:
			return _local_path_for(parts.path)
		# Many Item.image values are absolute URLs to this site's public files
		# under another domain (e.g. https://portal.cottonvalley.net/files/x.jpg).
		# Use the local copy when there is one; public files are public anyway.
		if parts.path.startswith("/files/"):
			try:
				return _local_path_for(parts.path)
			except FileNotFoundError:
				return None
		return None

	def load(path):
		mime = mimetypes.guess_type(path)[0] or "application/octet-stream"
		if mime.startswith("image/") and mime != "image/svg+xml":
			try:
				return _thumbnail(path)
			except Exception:
				pass  # unreadable by Pillow: embed the original bytes
		with open(path, "rb") as f:
			return f.read(), mime

	base_cls = getattr(wp_urls, "URLFetcher", None)
	if base_cls is not None:
		# WeasyPrint >= 66 (Frappe v15 pins 69, which dropped dict fetchers).
		class SiteFileFetcher(base_cls):
			def fetch(self, url, headers=None):
				path = resolve(url)
				if path:
					data, mime = load(path)
					return wp_urls.URLFetcherResponse(url, body=data, headers={"Content-Type": mime})
				return super().fetch(url, headers)

		return SiteFileFetcher(timeout=10)

	# Older WeasyPrint: plain function returning a dict.
	def fetcher(url, *args, **kwargs):
		path = resolve(url)
		if path:
			data, mime = load(path)
			return {"string": data, "mime_type": mime, "redirected_url": url}
		kwargs.setdefault("timeout", 10)
		return wp_urls.default_url_fetcher(url, *args, **kwargs)

	return fetcher


def render_catalog_pdf(html):
	"""Render catalog HTML to PDF bytes."""
	from weasyprint import HTML

	return HTML(string=html, base_url=get_url(), url_fetcher=get_url_fetcher()).write_pdf()


# ---------------------------------------------------------------------------
# Background job + status
# ---------------------------------------------------------------------------
def _status_key(job_id):
	return f"cotton_valley:catalog_pdf:{job_id}"


def _get_status(job_id):
	# expires=True: always read from redis, never the per-process local cache
	# (which would otherwise keep serving the first value read).
	return frappe.cache().get_value(_status_key(job_id), expires=True) or None


def _set_status(job_id, **values):
	status = _get_status(job_id) or {}
	status.update(values)
	frappe.cache().set_value(_status_key(job_id), status, expires_in_sec=STATUS_TTL)
	return status


def _get_own_status(job_id):
	job_id = str(job_id or "")
	status = _get_status(job_id) if job_id.isalnum() else None
	if not status or status.get("user") != frappe.session.user:
		frappe.throw(_("This PDF export was not found or has expired. Please generate it again."))
	return status


def check_report_permission(report_name):
	if report_name not in CATALOG_BUILDERS:
		frappe.throw(_("Unknown catalog report: {0}").format(report_name))
	if not frappe.get_doc("Report", report_name).is_permitted():
		frappe.throw(_("You are not permitted to access {0}").format(report_name), frappe.PermissionError)


@frappe.whitelist()
def start_catalog_pdf(report_name, filters=None):
	"""Queue PDF generation for a catalog report. Returns the job id to poll."""
	check_report_permission(report_name)

	if isinstance(filters, str):
		filters = frappe.parse_json(filters)
	filters = frappe._dict(filters or {})

	job_id = uuid.uuid4().hex
	_set_status(
		job_id,
		user=frappe.session.user,
		report_name=report_name,
		status="queued",
		queued_at=time.time(),
	)

	frappe.enqueue(
		"cotton_valley.api.catalog_pdf.run_catalog_pdf_job",
		queue="long",
		timeout=JOB_TIMEOUT,
		job_name=f"{report_name} PDF",
		catalog_job_id=job_id,
		report_name=report_name,
		filters=filters,
	)
	return {"job_id": job_id}


def run_catalog_pdf_job(catalog_job_id, report_name, filters):
	job_id = catalog_job_id
	_set_status(job_id, status="running", started_at=time.time())
	try:
		builder = frappe.get_attr(CATALOG_BUILDERS[report_name])
		filename, pdf = builder(frappe._dict(filters))
		_atomic_write(_export_path(job_id), pdf)
		status = _set_status(job_id, status="done", filename=filename, finished_at=time.time())
	except Exception:
		frappe.log_error(title=f"{report_name} PDF generation failed")
		status = _set_status(
			job_id,
			status="failed",
			error=_("PDF generation failed. Please try again or contact your administrator."),
			finished_at=time.time(),
		)

	frappe.publish_realtime(
		"catalog_pdf_status",
		{"job_id": job_id, "status": status.get("status")},
		user=status.get("user"),
	)
	_prune_cache()


@frappe.whitelist()
def get_catalog_pdf_status(job_id):
	status = _get_own_status(job_id)
	now = time.time()
	return {
		"status": status.get("status"),
		"filename": status.get("filename"),
		"error": status.get("error"),
		"elapsed": int(now - (status.get("queued_at") or now)),
	}


@frappe.whitelist()
def download_catalog_pdf(job_id):
	status = _get_own_status(job_id)
	path = _export_path(job_id)
	if status.get("status") != "done" or not os.path.isfile(path):
		frappe.throw(_("This PDF export was not found or has expired. Please generate it again."))

	with open(path, "rb") as f:
		frappe.local.response.filecontent = f.read()
	frappe.local.response.filename = status.get("filename") or "Catalog.pdf"
	frappe.local.response.type = "download"


def _prune_cache():
	"""Delete exports past STATUS_TTL and thumbnails unused for THUMB_TTL."""
	now = time.time()
	for root_dir, ttl in ((_exports_dir(), STATUS_TTL), (_thumbs_dir(), THUMB_TTL)):
		if not os.path.isdir(root_dir):
			continue
		for dirpath, _dirnames, filenames in os.walk(root_dir):
			for name in filenames:
				path = os.path.join(dirpath, name)
				try:
					if now - os.path.getmtime(path) > ttl:
						os.remove(path)
				except OSError:
					pass
