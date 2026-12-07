// Added by Trackinizer to the HTML Artifact pages it serves. When the canvas around
// this page asks for a picture, this page draws itself, because the canvas cannot
// read the pixels of a sandboxed frame. It does nothing until asked.
(() => {
  "use strict";
  var LIBRARY =
    "https://cdn.jsdelivr.net/npm/html-to-image@1.11.13/dist/html-to-image.js";
  var INTEGRITY =
    "sha384-Tha/42qsYmpYmQ07pX+nJzkKumO0BzKJxK/uzVc7xyBQxVCUgQBhQIG8L7vXK+9C";
  var loading = null;

  function load() {
    if (window.htmlToImage) return Promise.resolve(window.htmlToImage);
    if (loading === null) {
      loading = new Promise((resolve, reject) => {
        var script = document.createElement("script");
        script.src = LIBRARY;
        script.integrity = INTEGRITY;
        script.crossOrigin = "anonymous";
        script.onload = () => {
          resolve(window.htmlToImage);
        };
        script.onerror = () => {
          loading = null;
          reject(new Error("the capture library did not load"));
        };
        document.head.appendChild(script);
      });
    }
    return loading;
  }

  function reply(id, fields) {
    // The frame's origin is opaque and the parent's is unknown to it; the page that
    // embeds this one is limited to Trackinizer by frame-ancestors.
    window.parent.postMessage(
      Object.assign({ type: "trax-capture-result", id: id }, fields),
      "*",
    );
  }

  // The colour the browser fills the page's window with: html's background, else body's,
  // else white, which it draws under a page whose colour scheme differs from the app's
  // dark one. Left out, the picture is clear where the page paints nothing.
  function ground() {
    var colors = [document.documentElement, document.body].map((element) =>
      element ? getComputedStyle(element).backgroundColor : "",
    );
    return (
      colors.find((color) => color && !/^(transparent|rgba\(.*,\s*0\))$/.test(color)) ||
      "white"
    );
  }

  function capture(id) {
    load()
      .then((library) => {
        // The viewport as scrolled: the whole document, moved up and left, cut to the window.
        return library.toPng(document.documentElement, {
          width: window.innerWidth,
          height: window.innerHeight,
          pixelRatio: 1,
          skipFonts: true,
          backgroundColor: ground(),
          style: {
            transform: `translate(${-window.scrollX}px,${-window.scrollY}px)`,
          },
        });
      })
      .then(
        (png) => {
          reply(id, { png: png, width: window.innerWidth, height: window.innerHeight });
        },
        (error) => {
          reply(id, { error: String(error && error.message ? error.message : error) });
        },
      );
  }

  window.addEventListener("message", (event) => {
    var data = event.data;
    if (
      event.source !== window.parent ||
      !data ||
      data.type !== "trax-capture" ||
      typeof data.id !== "string"
    )
      return;
    capture(data.id);
  });
})();
