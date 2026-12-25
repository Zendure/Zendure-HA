# Change Add to HEMS from Home Assistant

This optional control covers a pair of SolarFlow 2400 AC+ units in the same owner-managed HEMS. It moves **one** unit at a time. The other stays in HEMS and may take over the load. There is no automatic return timer. Check the energy plan in the Zendure app after returning the unit.

## Use

1. Stop any external power controls and turn Distribution off. Check that both devices are online and that the selected device allows control.
2. In Settings → Devices & services → Zendure, open Configure. Select a device and consent to the owner account check. This uses an unofficial app interface and may sign you out of the mobile app. Use a trusted connection to Home Assistant.
3. Review the device shown. Leave the confirmation unchecked to finish without a change. The confirmation expires after two minutes.
4. To release the selected device, explicitly confirm removal. Wait for verification before using local power controls. This feature sends no power or schedule commands.
5. To return the device, stop local controls, turn Distribution off and open Configure again. Sign in, check the device and confirm the return. This works after a Home Assistant restart.

If the result is uncertain, check **Add to HEMS** in the Zendure app immediately. Restore the device to its original system there if needed. Running Configure again checks the original pair and clears the recovery record when it confirms both are already back. If the original system or devices have changed, reconcile them in the app.

## Why the extra sign-in?

The app switch changes cloud membership. A successful local write to the similarly named `hemsState` property does not establish that the cloud has released a device. The integration's normal developer token has no verified membership-write capability. The owner session is used only in the options flow and discarded on completion, dismissal or expiry. The integration saves neither the password nor the app token. A private Home Assistant storage record holds the selected serial, original system and device IDs, and product type until return is verified.

The check matches both local device identities to the owner list, device details and the same unshared system. The write uses the app's `hems/device/delete` or `hems/device/save` route. Each change is checked against fresh device and system data. Absence requires an explicit null assignment and absence from the original system list. A missing field, unexpected server, conflicting identity or missing peer blocks confirmation. A lost reply triggers reads only.

The [zendure_cloud implementation](https://github.com/Ebenhoeh80/zendure_cloud/tree/88d0e89dc0d1d8b240781919ad6f71b8145e1b11) provided the protocol reference. The adapted protocol module includes [its Apache 2.0 license](custom_components/zendure_ha/zendure/HEMS-LICENSE.txt).
