import * as React from "react";
import * as Messages from "../WebsocketMessages";

interface GuiComponentContext {
  folderDepth: number;
  setValue: (id: string, value: NonNullable<unknown>) => void;
  messageSender: (message: Messages.Message) => void;
  /** Send any update still held back by `messageSender`'s throttle, then send
   * this message right away. For messages that must not replace a pending
   * update or be replaced by a later one. */
  flushAndSend: (message: Messages.Message) => void;
  GuiContainer: React.FC<{ containerUuid: string; unwrapped?: boolean }>;
}

export const GuiComponentContext = React.createContext<GuiComponentContext>({
  folderDepth: 0,
  setValue: () => undefined,
  messageSender: () => undefined,
  flushAndSend: () => undefined,
  GuiContainer: () => {
    throw new Error("GuiComponentContext not initialized");
  },
});
