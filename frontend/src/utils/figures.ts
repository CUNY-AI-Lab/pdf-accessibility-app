import type { AppliedChange } from "../types";

/** What earlier versions of the app stored about an image, in the words the pages use now. */
const DETAILS: Record<string, string> = {
  "The model updated this figure description.": "Description written by AI.",
  "The model hid this figure from assistive technology.": "Screen readers skip this image because it looks decorative.",
  "Manually edited figure description.": "Description written by you.",
  "The app could not describe this figure, so it has no alt text. Add a description before distribution.": "The app could not describe this image. Write a description, or mark it as decorative.",
};

export function figureIndex({ metadata }: AppliedChange): number | null {
  return typeof metadata.figure_index === "number" ? metadata.figure_index : null;
}
/** An image goes by its place in the PDF, whatever was done to it. */
export function changeTitle(change: AppliedChange): string {
  const index = figureIndex(change);
  return index === null ? change.title : `Image ${index + 1}`;
}
export function changeDetail({ detail }: AppliedChange): string {
  return DETAILS[detail] ?? detail;
}
export function isDecorative({ after }: AppliedChange): boolean {
  return after.status === "rejected" || after.edited_text === "decorative";
}
/** The description screen readers would read, or for a decorative image the one it had before. */
export function description({ after }: AppliedChange): string {
  const written = [after.edited_text, after.generated_text].find((text) => typeof text === "string" && text !== "" && text !== "decorative");
  return typeof written === "string" ? written : "";
}
