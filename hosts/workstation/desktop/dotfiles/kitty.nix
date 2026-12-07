_: {

  # Frosted glass: a translucent background plus KWin's blur behind it.
  # background_blur asks the compositor to blur, so it needs KWin's Blur
  # effect enabled (System Settings > Desktop Effects > Blur, on by default).
  # Blur strength/noise is a KWin setting, not a kitty one.
  programs.kitty = {
    enable = true;
    themeFile = "gruvbox-dark"; # match alacritty
    font = {
      name = "JetBrainsMono Nerd Font";
      size = 12;
    };
    settings = {
      background_opacity = "0.70";
      background_blur = 1; # any value > 0 turns compositor blur on under KDE
      dynamic_background_opacity = true; # ctrl+shift+a then m / l to adjust live

      # Soft edges so the glass reads as a pane, not a box of text.
      window_padding_width = 10;
      hide_window_decorations = false;
      cursor_shape = "beam";
      cursor_trail = 3;

      tab_bar_style = "powerline";
      tab_powerline_style = "slanted";
      confirm_os_window_close = 0;
      enable_audio_bell = false;
    };
  };
}
