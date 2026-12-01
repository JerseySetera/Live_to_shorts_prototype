/* LIVE-to-Shorts - vanilla JS: upload progress, job polling, clip player.
   No frameworks, no external services. */

(function () {
  "use strict";

  /* ------------------------------------------------------------ sidebar -- */
  var toggle = document.getElementById("menu-toggle");
  var sidebar = document.getElementById("sidebar");
  if (toggle && sidebar) {
    toggle.addEventListener("click", function () {
      sidebar.classList.toggle("open");
    });
  }

  /* --------------------------------------------------------- confirm ----- */
  // Any form with data-confirm="message" asks for confirmation first.
  document.addEventListener("submit", function (event) {
    var form = event.target;
    var message = form.getAttribute("data-confirm");
    if (message && !window.confirm(message)) {
      event.preventDefault();
    }
  });

  /* ------------------------------------------------------- auto submit --- */
  // data-autosubmit: submit the closest form when the element changes.
  document.addEventListener("input", function (event) {
    var el = event.target;
    if (el.hasAttribute && el.hasAttribute("data-autosubmit")) {
      clearTimeout(el._t);
      el._t = setTimeout(function () {
        var form = el.closest("form");
        if (form) form.requestSubmit ? form.requestSubmit() : form.submit();
      }, 350);
    }
  });

  /* ------------------------------------------------------ upload prog ---- */
  var dropzone = document.getElementById("dropzone");
  var fileInput = document.getElementById("video-file");
  var uploadForm = document.getElementById("upload-form");
  var progressBox = document.getElementById("upload-progress");
  var progressBar = progressBox ? progressBox.querySelector("i") : null;
  var progressPct = progressBox ? progressBox.querySelector("[data-pct]") : null;
  var progressState = progressBox ? progressBox.querySelector("[data-state]") : null;

  if (dropzone && fileInput) {
    dropzone.addEventListener("click", function () { fileInput.click(); });
    dropzone.addEventListener("dragover", function (e) {
      e.preventDefault(); dropzone.classList.add("drag");
    });
    dropzone.addEventListener("dragleave", function () { dropzone.classList.remove("drag"); });
    dropzone.addEventListener("drop", function (e) {
      e.preventDefault();
      dropzone.classList.remove("drag");
      if (e.dataTransfer && e.dataTransfer.files.length) {
        fileInput.files = e.dataTransfer.files;
        updateFileName();
      }
    });
    fileInput.addEventListener("change", updateFileName);
  }

  function updateFileName() {
    var dzTitle = dropzone && dropzone.querySelector(".dz-title");
    if (fileInput.files && fileInput.files.length && dzTitle) {
      var f = fileInput.files[0];
      var mb = (f.size / (1024 * 1024)).toFixed(1);
      dzTitle.textContent = f.name + "  (" + mb + " MB)";
    }
  }

  if (uploadForm) {
    uploadForm.addEventListener("submit", function (event) {
      event.preventDefault();
      if (!fileInput.files.length) {
        window.alert("Choose a video file first.");
        return;
      }
      var file = fileInput.files[0];
      var xhr = new XMLHttpRequest();
      // Raw body to the streaming endpoint: the server writes it to disk once
      // (no multipart spooling into the system temp folder).
      var baseAction = uploadForm.action.split("?")[0].replace(/\/$/, "");
      xhr.open("POST", baseAction + "/stream?filename=" + encodeURIComponent(file.name));
      xhr.setRequestHeader("Content-Type", "application/octet-stream");
      var submitBtn = uploadForm.querySelector("button[type=submit]");
      if (submitBtn) submitBtn.disabled = true;
      window.onbeforeunload = function () { return "An upload is in progress."; };
      xhr.upload.addEventListener("progress", function (e) {
        if (!e.lengthComputable || !progressBar) return;
        var pct = Math.round((e.loaded / e.total) * 100);
        progressBar.style.width = pct + "%";
        if (progressPct) progressPct.textContent = pct + "%";
        if (progressState) progressState.textContent = pct < 100 ? "Uploading…" : "Validating with FFprobe…";
      });
      xhr.addEventListener("loadend", function () {
        window.onbeforeunload = null;
        if (submitBtn) submitBtn.disabled = false;
      });
      xhr.addEventListener("load", function () {
        // Server answers with a redirect (303) - follow it manually.
        if (xhr.status >= 200 && xhr.status < 400) {
          var location = xhr.getResponseHeader("Location") || xhr.responseURL;
          if (location) { window.location.href = location; return; }
        }
        if (progressState) progressState.textContent = "Upload failed (HTTP " + xhr.status + ")";
        try {
          var body = JSON.parse(xhr.responseText);
          if (body && body.detail) window.alert(body.detail);
        } catch (ignored) { /* fall through */ }
        if (xhr.status >= 400) {
          window.location.href = uploadForm.action.split("?")[0] +
            (uploadForm.action.indexOf("?") > -1 ? uploadForm.action.slice(uploadForm.action.indexOf("?")) : "") +
            (uploadForm.action.indexOf("?") > -1 ? "&" : "?") +
            "err=" + encodeURIComponent("Upload failed (HTTP " + xhr.status + "). Check the server log.");
        }
      });
      xhr.addEventListener("error", function () {
        if (progressState) progressState.textContent = "Network error during upload";
      });
      if (progressBox) progressBox.classList.add("show");
      xhr.send(file);
    });
  }

  /* ------------------------------------------------------- job polling --- */
  var pollers = document.querySelectorAll("[data-jobs-url]");
  if (pollers.length) {
    pollers.forEach(function (container) {
      var url = container.getAttribute("data-jobs-url");
      var interval = parseInt(container.getAttribute("data-jobs-interval") || "2500", 10);

      function refresh() {
        fetch(url, { headers: { "Accept": "text/html" } })
          .then(function (r) { return r.ok ? r.text() : null; })
          .then(function (html) {
            if (html !== null) container.innerHTML = html;
          })
          .catch(function () { /* server briefly busy - keep the last values */ });
      }
      refresh();
      setInterval(refresh, interval);
    });
  }

  /* --------------------------------------------------------- clip player -- */
  var player = document.getElementById("clip-player");
  if (player) {
    var stopAt = null;

    function toSeconds(value) {
      value = String(value || "").trim();
      if (!value) return NaN;
      if (value.indexOf(":") === -1) return parseFloat(value);
      var parts = value.split(":").map(parseFloat);
      if (parts.some(isNaN)) return NaN;
      var seconds = 0;
      parts.forEach(function (p) { seconds = seconds * 60 + p; });
      return seconds;
    }

    function fmt(seconds) {
      seconds = Math.max(0, seconds || 0);
      var h = Math.floor(seconds / 3600);
      var m = Math.floor((seconds % 3600) / 60);
      var s = Math.floor(seconds % 60);
      var ms = Math.round((seconds - Math.floor(seconds)) * 1000);
      var base = (h < 10 ? "0" : "") + h + ":" + (m < 10 ? "0" : "") + m + ":" + (s < 10 ? "0" : "") + s;
      return base + "." + String(ms).padStart(3, "0");
    }

    var startInput = document.getElementById("clip-start");
    var endInput = document.getElementById("clip-end");
    var statusLine = document.getElementById("player-status");

    window.clipFmt = fmt;
    window.clipToSeconds = toSeconds;

    function currentRange() {
      return { start: toSeconds(startInput && startInput.value), end: toSeconds(endInput && endInput.value) };
    }

    // Buttons inside any clip card act on that card's inputs.
    document.addEventListener("click", function (event) {
      var btn = event.target.closest("[data-clip-action]");
      if (!btn) return;
      var action = btn.getAttribute("data-clip-action");
      var card = btn.closest("[data-clip-card]");
      var video = card ? card.querySelector("video") : player;
      var cardStart = card ? card.querySelector("[name=start_time]") : startInput;
      var cardEnd = card ? card.querySelector("[name=end_time]") : endInput;

      if (!video) return;
      var range = {
        start: toSeconds(cardStart && cardStart.value),
        end: toSeconds(cardEnd && cardEnd.value)
      };

      if (action === "play-range") {
        if (isNaN(range.start) || isNaN(range.end)) return;
        stopAt = range.end;
        video.currentTime = range.start;
        video.play().catch(function () {});
      } else if (action === "set-start") {
        if (cardStart) cardStart.value = fmt(video.currentTime);
        var status = card && card.querySelector("[data-range-status]");
        if (status) status.textContent = "Start set to " + fmt(video.currentTime);
      } else if (action === "set-end") {
        if (cardEnd) cardEnd.value = fmt(video.currentTime);
        var st2 = card && card.querySelector("[data-range-status]");
        if (st2) st2.textContent = "End set to " + fmt(video.currentTime);
      } else if (action === "now-start" && startInput) {
        startInput.value = fmt(video.currentTime);
      } else if (action === "now-end" && endInput) {
        endInput.value = fmt(video.currentTime);
      } else if (action === "pause") {
        video.pause();
        stopAt = null;
      }
    });

    player.addEventListener("timeupdate", function () {
      if (stopAt !== null && player.currentTime >= stopAt) {
        player.pause();
        stopAt = null;
        if (statusLine) statusLine.textContent = "Segment finished.";
      } else if (statusLine) {
        statusLine.textContent = "t = " + fmt(player.currentTime);
      }
    });

    // Live range readout when the operator scrubs.
    if (startInput && endInput) {
      [startInput, endInput].forEach(function (input) {
        input.addEventListener("change", function () {
          var r = currentRange();
          var status = document.getElementById("range-status");
          if (status && !isNaN(r.start) && !isNaN(r.end)) {
            var d = r.end - r.start;
            status.textContent = "Duration " + d.toFixed(1) + "s" +
              (d < 15 ? " (min 15s)" : d > 45 ? " (max 45s)" : " ✓");
            status.style.color = d < 15 || d > 45 ? "#f5b544" : "#35d07f";
          }
        });
      });
    }
  }

  /* ------------------------------------------------------ upload check --- */
  var probeForm = document.getElementById("upload-form");
  if (probeForm) {
    probeForm.addEventListener("invalid", function () {}, true);
  }

  /* -------------------------------------------- auto-dismiss flash after -- */
  setTimeout(function () {
    document.querySelectorAll(".flash").forEach(function (el) {
      if (el.classList.contains("flash-ok")) {
        el.style.transition = "opacity .4s";
        el.style.opacity = "0";
        setTimeout(function () { el.remove(); }, 450);
      }
    });
  }, 7000);
})();
