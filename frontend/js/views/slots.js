(function (global) {
  const { defineComponent, ref, onMounted, h } = Vue;

  function traceBadge(t) {
    if (t.event_type === "slot_acquired") {
      return h("span", { class: "badge ok" }, "挂牌成功 · " + (t.winner || ""));
    }
    if (t.event_type === "slot_denied") {
      // 落选路只留痕、不发牌：明确画成“抢牌失败·未挂牌”，绝不能显示为占用成功。
      return h(
        "span",
        { class: "badge err", title: "持有人 " + (t.winner || "") },
        "抢牌失败·未挂牌 · " + (t.loser || "")
      );
    }
    if (t.event_type === "slot_released") {
      return h("span", { class: "badge" }, "释放 · " + (t.winner || ""));
    }
    return h("span", { class: "badge" }, t.event_type || "");
  }

  const SlotsView = defineComponent({
    name: "SlotsView",
    setup() {
      const slots = ref([]);
      const pick = ref("K3");
      const msg = ref("");
      const err = ref("");

      async function load() {
        const res = await GlassApi.shipping.slots();
        slots.value = res.items || [];
      }

      async function acquire() {
        err.value = "";
        msg.value = "";
        try {
          const code = (pick.value || "").trim();
          const r = await GlassApi.shipping.acquireLock(code);
          msg.value =
            "占用成功：窑位 " + code + " 的正式占用牌 " + (r.plate_code || r.token || "");
          // 挂牌后必须重拉页面，让正式牌与双路留痕表格立即对齐。
          await load();
        } catch (e) {
          err.value = e.message;
          // 抢牌失败也会产生 slot_denied 留痕，刷新后在留痕区可见。
          await load().catch(function () {});
        }
      }

      async function release() {
        err.value = "";
        msg.value = "";
        try {
          await GlassApi.shipping.releaseLock((pick.value || "").trim());
          msg.value = "已释放占用牌";
          await load();
        } catch (e) {
          err.value = e.message;
        }
      }

      onMounted(load);

      function pct(s) {
        return Math.round((s.occupied_count / s.capacity_tubes) * 100);
      }

      function plateCell(s) {
        const plate = s.plate;
        const owner = plate ? plate.owner : s.lock_owner || "—";
        const code = plate ? plate.plate_code || plate.token || "" : "";
        return h("td", {}, [
          h("div", { style: "font-weight:600" }, owner),
          code
            ? h("div", { style: "font-size:0.75rem;opacity:0.72" }, code)
            : h("div", { style: "font-size:0.75rem;opacity:0.55" }, "无正式占用牌"),
        ]);
      }

      function traceCell(s) {
        const traces = s.race_traces || [];
        if (!traces.length) return h("td", { style: "opacity:0.55" }, "—");
        const shown = traces.slice(0, 2).map(traceBadge);
        const extra = traces.length > 2 ? h("div", { style: "font-size:0.72rem;opacity:0.7" }, "另有 " + (traces.length - 2) + " 条留痕见下方编年") : null;
        return h("td", {}, [h("div", { style: "display:flex;flex-direction:column;gap:0.25rem" }, shown), extra]);
      }

      function allTraces() {
        const out = [];
        slots.value.forEach(function (s) {
          (s.race_traces || []).forEach(function (t) {
            out.push({ slot_code: s.slot_code, trace: t });
          });
        });
        return out;
      }

      return function render() {
        const traces = allTraces();
        const k3 = slots.value.find(function (s) { return s.slot_code === "K3"; });
        return h("div", {}, [
          h("h2", { class: "page-title" }, "窑位占用"),
          err.value ? h("div", { class: "alert error" }, err.value) : null,
          msg.value ? h("div", { class: "alert ok" }, msg.value) : null,
          h("div", { class: "card" }, [
            h("label", {}, "窑位编码（玻璃拉管-07 争用夹具：K3）"),
            h("input", {
              value: pick.value,
              onInput: function (e) {
                pick.value = e.target.value;
              },
            }),
            h("div", { class: "toolbar" }, [
              h("button", { onClick: acquire }, "领取占用牌"),
              h("button", { class: "secondary", onClick: release }, "释放"),
            ]),
            k3
              ? h("div", { class: "alert ok", style: "margin-top:0.6rem" },
                  "K3 当前正式占用牌：" +
                    (k3.active_plate_count === 1 && k3.plate ? k3.plate.owner + "（唯一持有人）" : "无") +
                    "；落选抢牌只入编年留痕，不计占用。")
              : null,
          ]),
          h("div", { class: "card" }, [
            h(
              "table",
              { class: "data" },
              h("thead", {}, [
                h("tr", {}, [
                  h("th", {}, "窑位"),
                  h("th", {}, "区段"),
                  h("th", {}, "管支占用"),
                  h("th", {}, "占用率"),
                  h("th", {}, "正式占用牌 / 持有人"),
                  h("th", {}, "抢牌留痕"),
                ]),
              ]),
              h(
                "tbody",
                {},
                slots.value.map(function (s) {
                  return h("tr", { key: s.id }, [
                    h("td", { style: "font-weight:600" }, s.slot_code),
                    h("td", {}, s.zone),
                    h("td", {}, s.occupied_count + " / " + s.capacity_tubes),
                    h("td", {}, pct(s) + "%"),
                    plateCell(s),
                    traceCell(s),
                  ]);
                })
              )
            ),
          ]),
          h("div", { class: "card" }, [
            h("h3", {}, "双路抢牌编年留痕（acquired 为正式挂牌，denied 为落选未挂牌）"),
            traces.length === 0
              ? h("p", { style: "opacity:0.6" }, "暂无抢占留痕")
              : h(
                  "table",
                  { class: "data" },
                  h("thead", {}, [
                    h("tr", {}, [
                      h("th", {}, "窑位"),
                      h("th", {}, "事件"),
                      h("th", {}, "胜方"),
                      h("th", {}, "负方"),
                      h("th", {}, "时间 UTC"),
                    ]),
                  ]),
                  h(
                    "tbody",
                    {},
                    traces.map(function (row, idx) {
                      const t = row.trace;
                      return h("tr", { key: row.slot_code + "-" + (t.id || idx) }, [
                        h("td", {}, row.slot_code),
                        h("td", {}, traceBadge(t)),
                        h("td", {}, t.winner || "—"),
                        h("td", {}, t.loser || "—"),
                        h("td", {}, t.created_at || "—"),
                      ]);
                    })
                  )
                ),
          ]),
        ]);
      };
    },
  });

  global.GlassSlotsView = SlotsView;
})(window);
