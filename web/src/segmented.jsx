// The segmented control of the design system: tabs with a sliding pill, arrow keys move between them.
export function Segmented({ value, onChange, options, label, small }) {
  const idx = options.findIndex((o) => o.value === value);
  const onKeyDown = (e) => {
    const last = options.length - 1;
    const next = { ArrowRight: idx === last ? 0 : idx + 1, ArrowLeft: idx === 0 ? last : idx - 1, Home: 0, End: last }[e.key];
    if (next === undefined) return;
    e.preventDefault();
    onChange(options[next].value);
    e.currentTarget.querySelectorAll('[role="tab"]')[next].focus();
  };
  return (
    <div className={'seg' + (small ? ' small' : '')} role="tablist" aria-label={label} style={{ '--n': options.length }} onKeyDown={onKeyDown}>
      <span className="seg-pill" style={{ transform: `translateX(${idx * 100}%)` }} />
      {options.map((o) => (
        <button key={o.value} role="tab" aria-selected={o.value === value} tabIndex={o.value === value ? 0 : -1}
          aria-label={o.ariaLabel} className="seg-btn press" onClick={() => onChange(o.value)}>
          {o.label}{o.badge ? <span className="seg-badge">{o.badge}</span> : null}
        </button>
      ))}
    </div>
  );
}
