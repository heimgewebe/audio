# Audiozentrale operating modes v1

Stand: 3. September 2026

## Entscheidung

Die Produktoberfläche führt einen kleinen Betriebsmodusvertrag oberhalb der
bestehenden Audioautoritäten ein. Der Vertrag ist eine Orchestrierungs- und
Wahrheitsschicht, keine neue Audioengine und keine zweite Routingwahrheit.

Ausführbar sind zunächst:

- `desktop-listening`: Desktop, Spotify und Browser über den gemeinsamen
  PipeWire-/MOTU-Pfad. Jede erforderliche Wirkung wird ausschließlich an
  `desktop-mixed-transition-v1` delegiert.
- `qobuz-reference`: der vorhandene QBZD-/QConnect-/ALSA-Direct-Pfad. Die
  Audiozentrale startet, stoppt oder simuliert keinen Qobuz-Player. Sie bindet
  den Sollmodus nur, wenn der aktuelle Doctor-Readback den QBZD-Referenzprovider
  positiv als bereit bestätigt.

`recording` wird als beobachteter Betriebszustand aus dem bestehenden
Recordervertrag projiziert, besitzt aber bewusst **keine** eigene
Operating-Mode-Wirkung: Plan, Start, Stop und Recovery bleiben ausschließlich
beim Recorder. Im Leerlauf zeigt der Modus `attention` mit erforderlicher
Startprüfung, während einer gebundenen Aufnahme `ready`/`recording` und bei
Recovery-Bedarf `recovering`.

`performance` folgt demselben Muster für den bereits vorhandenen Spielweg. Die
Projektion bindet die aktuelle Roland-Anwesenheit aus dem Audio-Doctor an den
Buckelwal-Readback. Nur wenn Roland aktuell beobachtet, die Wal-Runtime lesbar
und aktiv **und** dort eine nichtleere MIDI-Quelle gebunden ist, ergibt sich
`ready`/`playing`. Ein beobachtetes Roland FP-30X bei lesbarer, aber inaktiver
Wal-Runtime ergibt `attention` mit `performance-start-required`. Fehlt das
Roland, ist die Wal-Runtime nicht lesbar oder läuft sie ohne gebundene
MIDI-Quelle, bleibt der Zustand `blocked`. Start, Stop, Moduswahl und Recovery
bleiben ausschließlich bei der bestehenden Walsteuerung; es gibt weiterhin
**keine** zweite Operating-Mode-Wirkung für Spielen.

## Wahrheitsebenen

Der Snapshot projiziert vier orthogonale Ebenen:

- `configured`: expliziter Sollmodus aus einem privaten Zustandsbeleg;
- `observed`: aktuell beobachteter Signalbesitzer und Signalweg;
- `physical`: aktuelle MOTU- und Roland-Anwesenheit aus dem Audio-Doctor;
- `executable`: ob der jeweilige bestehende Wirkvertrag jetzt sicher aufgerufen
  werden darf.

Diese Ebenen werden nicht ineinander umgedeutet. Insbesondere belegt ein
konfigurierter Qobuz-Modus keine laufende Wiedergabe, eine verbundene
QConnect-Sitzung kein Track-Native und ein PipeWire-Standardziel keine physische
MOTU-Anwesenheit. Zusätzlich trennt die Qobuz-Projektion **Verfügbarkeit** von
**Renderer-Aktivierung**: `ready` bedeutet, dass QBZD als QConnect-/ALSA-Ziel
bereitsteht. Ein laufender Direct-Pfad ist erst belegt, wenn der benachbarte
MOTU-PCM aktuell QBZD gehört. Gehört ein laufender MOTU-PCM stattdessen PipeWire
oder einem anderen Prozess, wird `peer-playback-observed` mit erforderlicher
Qobuz-Connect-Übergabe projiziert. Im Leerlauf bleibt die Renderer-Aktivierung
bewusst `unproven`.

Für Recording gilt dieselbe Trennung: eine beobachtete MOTU-Quelle belegt weder
RØDE-Verkabelung noch 48 V, Gain oder einen freigegebenen Mikrofonkanal. Erst der
Recorderplan bindet Quellen-Hash, physische Fakten und Labor-Gates. Der
Betriebsmodus übernimmt nur diese Projektion und erzeugt keinen zweiten Plan.

Für Spielen gilt analog: `roland_fp_30x=true` belegt nur die aktuelle
Hardwarebeobachtung. `whale.active=true` belegt zusätzlich die laufende
Buckelwal-Runtime. Daraus wird bewusst **kein** unbeobachteter Ausgangspfad über
MOTU, Lake People oder Focal hergeleitet. Der angezeigte aktive Signalweg endet
deshalb bei `Buckelwal Live`, solange keine eigene aktuelle Ausgangsevidenz
vorliegt. Wenn mehrere Aktivitäten zugleich sichtbar wären, hat eine laufende
Aufnahme Vorrang vor aktivem Spielen; danach folgen Qobuz-Direct und der
vorbereitete Desktop-Pfad.

Die Produktzustände sind `ready`, `transitioning`, `attention`, `blocked` und
`recovering`. QConnect `retrying` oder `reconnecting` wird sichtbar als
`recovering` projiziert. Ein unlesbarer QBZD-Readback bleibt `attention` oder
`blocked`; er wird niemals als Bereitschaft angenommen.

## Transition

Die lokale API akzeptiert ausschließlich einen expliziten `POST` auf
`/api/v1/actions/operating-mode` mit `request_id` und `target_mode`, lokaler
Origin-Prüfung und dem vorhandenen Aktionstoken. `GET`, `HEAD`, Seitenaufruf und
Refresh lesen nur und schreiben weder den Modusbeleg noch Audiozustand.

Vor jeder Wirkung werden Doctor, Recorder, Buckelwal und Dauersong frisch
gelesen. Aktive oder zu bergende Aufnahmen sowie aktive Wal-/Dauersong-Pfade
blockieren die Hörmodustransition. Laufende, QBZD-eigene MOTU-Wiedergabe
blockiert den Wechsel zu Desktop: Die Audiozentrale stoppt keinen fremden
Player.

Für Desktop wird zunächst der bestehende private, hashgebundene
`desktop-mixed`-Plan erzeugt und anschließend über dessen typed Apply-Vertrag
ausgeführt. Sein kanonisches privates Journal bleibt mit CLI und UI gemeinsam
unter `~/.local/state/audio/profile-transitions-v1/`; der Modusbeleg selbst liegt
weiter im von systemd verwalteten `StateDirectory`. Die statische UI-Unit behält
`ProtectHome=read-only` und erlaubt nur die drei exakten Schreibwurzeln für
Recorder-Ausgabe, Recorder-State und dieses Transition-Journal. Ein
releasegebundener `ExecStartPre` in `audio_control.py` legt diese Pfade vor dem
Sandbox-Start sicher und ohne Audioeffekt an; abweichende Laufzeitpfade werden
fail-closed abgewiesen.

Die Transition-Laufzeitclosure aus Transition, Planner, Doctor, Physical-/Labor-
Vertrag, Profilkatalog und den dafür gelesenen Inventaren ist für neue Releases
hashgebunden. Beim ersten Upgrade bleibt ein alter Releasebeleg lesbar, aber
Desktop-Routing ist so lange blockiert, bis der neue Deployer diese vollständige
Closure revisionsgebunden in den Releasebeleg aufgenommen hat. Kandidaten dürfen
vor Marker-Erzeugung nur im kanonischen privaten Deployment-Validation-Tree
getestet werden; ein aktivierter markerloser Release bleibt blockiert.

Der Betriebsmodus gilt erst als erfolgreich, wenn ein neuer
Audio-Doctor-Readback MOTU als anwesend sowie `motu-m2`, 48 kHz und 1024 Frames
als Desktopzustand bestätigt und kein QBZD-PCM mehr läuft. Für Qobuz ist ein
aktueller, bereiter `qbzd-qconnect`-Provider die Postcondition; Wiedergabe und
Track-Native sind dafür ausdrücklich nicht erforderlich. Die Audiozentrale
behauptet daraus aber keine aktive Rendererwahl. Wenn bei gewähltem
`qobuz-reference` ein fremder laufender MOTU-Besitzer beobachtet wird, fordert
die UI ausdrücklich die Auswahl von `Heim-PC · MOTU M2` im Qobuz-Connect-Picker
an. Ein automatisches Renderer-Takeover findet nicht statt.

## Antwortverlust und Wiederholung

Vor einer möglichen Desktopwirkung wird die Request-ID atomar mit Zustand
`transitioning` persistiert. Fehlt danach die Postcondition, bleibt der Beleg
`recovering`. Eine Wiederholung mit derselben Request-ID führt die Wirkung
nicht erneut aus, sondern liest nur den autoritativen Zustand zurück. Eine neue
Request-ID wird blockiert, bis der unklare Vorgang mit seiner ursprünglichen ID
aufgelöst ist.

Ist die Postcondition trotz verlorener oder fehlerhafter Wirkantwort erreicht,
wird der Vorgang als abgeglichen abgeschlossen. Ob dabei Audio tatsächlich
mutiert wurde, bleibt in diesem Fall `null` statt unbelegt `true` oder `false`
zu behaupten. Ein bereits erfolgreich belegter Request ist idempotent und
verursacht bei Wiederholung keine Wirkung.

## Track-Native-Grenze

`TRACK-NATIVE ✓` darf nur aus dem bestehenden Current-Track-Gate des Doctors
projiziert werden: laufender, QBZD-eigener MOTU-PCM, stabile QBZD-/ALSA-Snapshots,
DirectHardware und exakt passende Rate. Die Modusprojektion verschärft dies
zusätzlich, indem sie Rate und Kennzeichnung nur bei aktuell beobachteter
QBZD-Wiedergabe freigibt. Connected, ready, prepared oder pausiert reichen
nicht.

Bluetooth bleibt read-only. Der Pioneer besitzt einen separat abgefragten
IP-Zustand und lokal eine eng begrenzte, rückleseverifizierte Hörmoduswahl.
Fehlende physische Fakten werden als offen gezeigt und nicht aus
Softwarebeobachtung abgeleitet. Siehe [Pioneer-Integration](pioneer-integration-v1.md).
