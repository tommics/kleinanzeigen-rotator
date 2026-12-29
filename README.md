# Kleinanzeigen Rotator

Add-on (App) für Home Assistant OS. Es stellt nicht verkaufte Anzeigen auf kleinanzeigen.de automatisch neu ein und senkt
dabei den Preis bis zu deinem Mindestpreis. Anzeigen erstellst du weiter in der iOS-App.

> **Risiko:** Automatisierter Zugriff und das Löschen und Neu-Einstellen verstoßen vermutlich gegen die Nutzungsbedingungen
> von kleinanzeigen.de. Anzeigen können gelöscht und dein Konto kann gesperrt werden. Nutzung auf eigene Gefahr.

## So arbeitet es

1. Täglich um 18:30 Uhr liest es deine Anzeigen und importiert neue.
2. Ist eine Anzeige 14 Tage alt, wird sie frisch heruntergeladen (Änderungen aus der App bleiben erhalten), 10 % günstiger
   neu veröffentlicht, und danach wird die alte gelöscht.
3. Beim Mindestpreis (Vorgabe: 60 % des ersten Preises, je Artikel änderbar) läuft es ohne weitere Senkung weiter.
4. Löschst du eine Anzeige, gilt sie als verkauft. Reservierte Anzeigen pausieren.

Captchas und SMS-Codes löst das Add-on nicht. Es meldet sich, und du erledigst sie im Browser des Add-ons.

## Voraussetzungen

Raspberry Pi 4 oder 5 mit 64-Bit-Home-Assistant-OS, möglichst 4 GB RAM und etwa 3 GB freier Speicher.

## Installation

1. In Home Assistant das Add-on **Samba share** installieren, Benutzer und Passwort setzen, starten.
2. Am Computer die Freigabe `homeassistant.local` öffnen (Mac: Finder, Cmd+K, `smb://homeassistant.local`).
3. Den Ordner `kleinanzeigen_rotator` in die Freigabe `local_apps` kopieren (in älteren Versionen `addons`).
4. Einstellungen → Apps (früher Add-ons) → App-Store → Menü oben rechts → „Nach Updates suchen“.
   Unter „Lokale Apps“ den **Kleinanzeigen Rotator** installieren. Das dauert auf dem Pi einige Minuten.
5. In der Konfiguration Benutzername (E-Mail) und Passwort eintragen, „In der Seitenleiste anzeigen“ einschalten, starten.

## Erster Start

1. Im Heimnetz den Rotator öffnen und **Anmelden** antippen, dann **Browser öffnen**. Die Zugangsdaten für diese Ansicht stehen daneben.
2. Dort bei Kleinanzeigen anmelden, zurück im Rotator auf **Fertig** tippen.
3. **Abgleichen** antippen. Deine Anzeigen erscheinen, Mindestpreise prüfen.
4. Der **Testmodus** ist an: **Jetzt ausführen** schreibt nur ins Protokoll, was passieren würde.
5. Passt alles, **Automatik aktiv** einschalten. Am besten zuerst nur einen Artikel auf „Automatisch“ lassen.

## Einstellungen

| Option | Vorgabe | Bedeutung |
|---|---|---|
| `uhrzeit` | 18:30 | Täglicher Lauf |
| `intervall_tage` | 14 | Alter, ab dem neu eingestellt wird |
| `senkung_prozent` | 10 | Preissenkung je Runde |
| `mindestpreis_prozent` | 60 | Vorgabe für neue Artikel |
| `max_pro_lauf` | 4 | Höchstens so viele Artikel pro Tag |
| `max_anzeigen_30_tage` | 45 | Bremse: Neue und neu eingestellte Anzeigen der letzten 30 Tage zusammen |
| `benachrichtigung` | leer | z. B. `notify.mobile_app_iphone` für Push auf das iPhone |

## Sicherheit

- Das Kleinanzeigen-Passwort liegt unverschlüsselt auf dem Pi und in Home-Assistant-Backups.
- Port 6080 zeigt den angemeldeten Browser und ist nicht verschlüsselt. Nie im Router freigeben.

## Technik

Baut auf [kleinanzeigen-bot](https://github.com/Second-Hand-Friends/kleinanzeigen-bot) (AGPL-3.0) auf, der das Image und die Bedienung
der Website liefert. `rotator.py` ergänzt Zeitplan, Preislogik und Oberfläche. Ändert Kleinanzeigen seine Website, hilft meist
ein Neuaufbau des Add-ons („Neu erstellen“), weil dabei der aktuelle Bot geladen wird.

Tests: `python3 -m pytest tests` (benötigt `pytest pyyaml pillow jsonschema`)
