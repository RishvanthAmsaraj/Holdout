# How the dashboard is designed

It is a desk at a window. The sky behind it is New York's at this minute: dark before dawn, blue while the exchange is
open, amber at dusk. You know what time it is on the floor before you read a clock.

1. **Two layers.** What you steer with (places, search, the halt button) floats, and is glass: it bends what passes
   beneath it, and its edge catches light from where the sun stands. What you read lies still below, on calm sheets.
   There is never glass on glass, and no glass under a table of figures.
2. **What is held back is behind glass.** In the Lab, the end of the data is covered by a pane. You can lift it, and that
   goes on record: the certificate says how many variants had been run on those days before it was judged on them. The
   logo says the same, an H whose last stem stands apart.
3. **One line.** Every value that has a limit is drawn as a bar against the same vertical line, whatever its unit: percent
   of equity, orders a minute, seconds. Left of the line is allowed. An order that was refused is the one that crosses.
4. **Colour means something.** Green and red are gain and loss, red is also a refusal, amber is waiting. Nothing is
   coloured to look nice. No meaning rests on colour alone: gains carry a sign, rising candles are hollow and falling
   ones solid, buys are circles and sells squares. *Settings* has blue and orange for readers who cannot tell red from
   green, as trading terminals do.
5. **Words a person would say.** "Refused, too large for a market order", not `market_order_notional: False`. Sentence
   case, no capitals for labels, no codes. The setting's own name is in the tooltip.

**Finding your way.** Five places, in the order of the work: Home (what needs me), Markets (what is happening), Research
(is this idea any good), Trading (what went out, and what could go wrong), Journal (what came of it). On a phone they are
a dock under the thumb, which can be dragged. `/` or Ctrl K finds any symbol, page or thing to do. Whatever is chosen
opens beside its list, or as a sheet from below on a phone, and Escape or a pull closes it. In the Lab on a phone, the
picture of a run stays in sight while the knobs below it are turned.

**The glass.** `js/glass.js` works out for each pane how a ray enters a rounded edge (Snell's law) and hands the result to
the browser as an SVG displacement map, used as a backdrop. Only Chromium can do that. Every other browser shows the
frosted glass that the stylesheet draws, and so does anyone who chose it in *Settings* or asked the system for less
transparency. Reduced motion and higher contrast are honoured too. The sky is four colours and a light, worked out from
the time (`js/sky.js`); there is no picture. The exchange's holidays and short days come from its standing rules
(`js/exchange.js`), so the desk says "closed for Christmas" without asking anyone.

**Type.** Special Gothic, one variable family in three widths: wide for names and the logo, normal for text, narrow for
tables. Figures are tabular, so columns line up.

**Rules in code** (`tests/app/test_dashboard_static.py` holds them): no inline script or style, nothing loaded from another
host, no HTML ever built from a string, every risk limit and every rule of the engine said in words, licences beside what
is not ours.

**Where it comes from.** Apple's guidance on its glass material, which keeps it to the layer that navigates; J.P. Morgan's
open Salt design system on density; Bloomberg's work on colour vision deficiency; and the state colours of trading
terminals. The price chart is TradingView's Lightweight Charts.
