// Catalog report PDFs are generated in a background job (large categories take
// minutes to render and used to hit the gateway timeout). This queues the job,
// shows progress, polls for completion and downloads the finished PDF.
frappe.provide("cotton_valley.catalog_pdf");

cotton_valley.catalog_pdf.generate = function (report_name, filters) {
	const API = "cotton_valley.api.catalog_pdf";
	const POLL_MS = 3000;

	const dialog = new frappe.ui.Dialog({
		title: __("Generating {0} PDF", [__(report_name)]),
		fields: [{ fieldname: "status_html", fieldtype: "HTML" }],
	});
	const set_message = (html) => dialog.fields_dict.status_html.$wrapper.html(html);
	const fmt_elapsed = (s) => (s >= 60 ? `${Math.floor(s / 60)}m ${s % 60}s` : `${s}s`);

	let finished = false;
	let timer = null;

	const download_url = (job_id) =>
		`/api/method/${API}.download_catalog_pdf?job_id=${encodeURIComponent(job_id)}`;

	const trigger_download = (job_id, filename) => {
		const a = document.createElement("a");
		a.href = download_url(job_id);
		a.download = filename || "";
		document.body.appendChild(a);
		a.click();
		a.remove();
	};

	const on_done = (job_id, filename) => {
		const link = `<a href="${download_url(job_id)}" download>${__("Download PDF")}</a>`;
		if (dialog.is_visible) {
			set_message(
				`<p>${__("Your PDF is ready and the download should start automatically.")}</p>
				<p>${__("If it does not, click here:")} ${link}</p>`
			);
			dialog.set_primary_action(__("Download PDF"), () => trigger_download(job_id, filename));
		} else {
			frappe.msgprint({
				title: __("{0} PDF ready", [__(report_name)]),
				message: link,
				indicator: "green",
			});
		}
		trigger_download(job_id, filename);
	};

	const on_failed = (error) => {
		const msg = frappe.utils.escape_html(error || __("PDF generation failed."));
		if (dialog.is_visible) {
			set_message(`<p class="text-danger">${msg}</p>`);
		} else {
			frappe.msgprint({ title: __("PDF generation failed"), message: msg, indicator: "red" });
		}
	};

	const poll = (job_id) => {
		frappe
			.xcall(`${API}.get_catalog_pdf_status`, { job_id })
			.then((r) => {
				if (finished) return;
				if (r.status === "done") {
					finished = true;
					on_done(job_id, r.filename);
				} else if (r.status === "failed") {
					finished = true;
					on_failed(r.error);
				} else {
					const state = r.status === "queued" ? __("Waiting in queue") : __("Generating PDF");
					set_message(
						`<p>${state}… <span class="text-muted">(${fmt_elapsed(r.elapsed || 0)})</span></p>
						<p class="text-muted small">${__(
							"Large catalogs can take a few minutes. You can close this dialog and keep working; you will be notified when the PDF is ready."
						)}</p>`
					);
					timer = setTimeout(() => poll(job_id), POLL_MS);
				}
			})
			.catch(() => {
				// Transient network/server error: keep trying.
				if (!finished) timer = setTimeout(() => poll(job_id), POLL_MS * 2);
			});
	};

	set_message(`<p>${__("Queuing PDF generation…")}</p>`);
	dialog.show();

	frappe
		.xcall(`${API}.start_catalog_pdf`, { report_name, filters })
		.then((r) => {
			// Realtime gives an instant update when socket.io is connected;
			// polling covers the case when it is not.
			const handler = (data) => {
				if (data && data.job_id === r.job_id) {
					clearTimeout(timer);
					if (!finished) poll(r.job_id);
				}
			};
			frappe.realtime.on("catalog_pdf_status", handler);
			const stop = setInterval(() => {
				if (finished) {
					frappe.realtime.off("catalog_pdf_status", handler);
					clearInterval(stop);
				}
			}, POLL_MS);
			poll(r.job_id);
		})
		.catch(() => dialog.hide());
};
